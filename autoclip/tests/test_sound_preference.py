"""Campaigns that can earn go first: a live `requires_sound:<campaign_id>` flag blocks a campaign (spec only).

Spec: sound-spec.md, sections 4 and 5, as replaced by spec-req.md section 3. A campaign whose submit form refused a
clip for the missing approved sound carries the kv flag `requires_sound:<campaign_id>` (the ISO time it was seen,
live for 7 days). The earlier "only as a last resort" rule is gone: a campaign with a live flag is blocked.

  * Post stage: a clip of a campaign WITH a live flag is never chosen for any account, not even when nothing else is
    eligible (the account skips with "no eligible clip"). Clips of the other campaigns keep the existing ordering.
  * Heavy picker (`autoclip.loop.pick_heavy_job`): a flagged campaign is never joined, fetched or clipped; campaigns
    without a live flag are worked in the existing order, and when only flagged campaigns have work the picker
    finds nothing.
  * A flag older than 7 days changes neither the post stage nor the picker.

Seams (same as test_loop_posting.py, test_retry_after_safe_failure.py and test_buffer_lanes.py): the real
`loop.post_stage(..., dry_run=True)` names the clip it would post (`clip` of the `would_post` result); the order of
all eligible clips is read by excluding the chosen clip and asking again. `loop.pick_heavy_job` runs for real with
sources in the database; scout, fetch, clip and track are no-ops. Ready clips are real rows with a file.

Not covered, because the spec leaves it open: the wording of any reason text other than "no eligible clip", and the
order of equal candidates.
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from conftest import iso, make_campaign
from loopkit import loop_accounts, neutralize_stages, pick_campaign, seed_ready_clip, utcnow
from test_join_gate_nospeech import add_sources, kv_set, use_settings  # noqa: F401

FLAGGED, GOOD, OTHER = "cr-flagged", "cr-good", "cr-other"
BOTH = ["instagram", "youtube"]


# ------------------------------------------------------------------------------------------------ the world
@pytest.fixture
def env(make_env, monkeypatch, public):
    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    use_settings(e, top_n_campaigns=10, clip_buffer=8)
    return e


@pytest.fixture
def loop():
    import importlib

    return importlib.import_module("autoclip.loop")


@pytest.fixture
def now():
    return utcnow()


def put(env, cid: str, score: float, status: str = "picked"):
    """A campaign every account of the fleet can work on (platforms instagram and youtube, a podcast brief)."""
    c = make_campaign(id=cid, url=f"https://www.contentrewards.example/c/{cid}", platforms=list(BOTH),
                      cpm_by_platform={p: 3.0 for p in BOTH}, score=float(score))
    pick_campaign(env, c, status=status)
    env.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(score), cid))
    env.conn.commit()
    return c


def clip(env, tmp_path, cid: str, name: str, score: float, platform: str = "instagram") -> int:
    path = tmp_path / f"{cid}-{name}.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    clip_id = seed_ready_clip(env, campaign_id=cid, path=path, platform=platform)
    payload = json.loads(env.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])
    payload.update(score=float(score), phash=f"ph-{cid}-{name}")
    env.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(payload), float(score), clip_id))
    env.conn.commit()
    return clip_id


def flag(env, cid: str, age: timedelta = timedelta(hours=2)) -> None:
    kv_set(env, f"requires_sound:{cid}", iso(utcnow() - age))


def order(env, loop, now, account: str = "ig1", limit: int = 12) -> list[int]:
    """Every clip the post stage would pick for the account, best first: ask, set the chosen one aside, ask again."""
    got: list[int] = []
    for _ in range(limit):
        out = loop.post_stage(env.conn, env.cfg, now=now, account_id=account, dry_run=True)
        if not out or out[0].get("action") != "would_post":
            break
        chosen = int(out[0]["clip"])
        got.append(chosen)
        env.conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (chosen,))
        env.conn.commit()
    return got


def restore(env, ids) -> None:
    env.conn.executemany("UPDATE clips SET status='ready' WHERE id=?", [(i,) for i in ids])
    env.conn.commit()


def first_pick(env, loop, now, account: str = "ig1"):
    out = loop.post_stage(env.conn, env.cfg, now=now, account_id=account, dry_run=True)
    assert out, "post_stage returned nothing"
    return out[0]


# ================================================================================================================
# 4. post stage
# ================================================================================================================
def test_a_clip_of_an_unflagged_campaign_is_chosen_before_a_higher_scored_clip_of_a_flagged_one(env, loop, now, tmp_path):
    put(env, FLAGGED, 90.0)
    put(env, GOOD, 40.0)
    high = clip(env, tmp_path, FLAGGED, "a", 95.0)
    low = clip(env, tmp_path, GOOD, "a", 60.0)

    assert order(env, loop, now) == [high, low], "setup: without a flag the higher scored clip goes first"
    restore(env, [high, low])
    flag(env, FLAGGED)
    res = first_pick(env, loop, now)
    assert res["action"] == "would_post" and res["clip"] == low, f"a clip of a campaign that can earn goes first: {res}"


def test_the_flagged_campaigns_clips_are_not_posted_even_when_nothing_else_is_eligible(env, loop, now, tmp_path):
    put(env, FLAGGED, 90.0)
    put(env, GOOD, 40.0)
    only = clip(env, tmp_path, FLAGGED, "a", 95.0)
    assert first_pick(env, loop, now)["clip"] == only, "setup: without a flag the clip is posted"
    flag(env, FLAGGED)
    res = first_pick(env, loop, now)
    assert res["action"] == "skip" and "no eligible clip" in res["reason"], f"a blocked campaign is never posted: {res}"


def test_flagged_clips_are_left_out_for_the_same_account_the_unflagged_ones_keep_their_order(env, loop, now, tmp_path):
    put(env, FLAGGED, 90.0)
    put(env, GOOD, 40.0)
    f1, f2 = clip(env, tmp_path, FLAGGED, "a", 95.0), clip(env, tmp_path, FLAGGED, "b", 85.0)
    g1, g2 = clip(env, tmp_path, GOOD, "a", 60.0), clip(env, tmp_path, GOOD, "b", 55.0)
    assert order(env, loop, now) == [f1, f2, g1, g2], "setup: without a flag the higher scored campaign goes first"
    restore(env, [f1, f2, g1, g2])
    flag(env, FLAGGED)
    assert order(env, loop, now) == [g1, g2], "no clip of the flagged campaign is ever chosen, the others keep their order"


def test_among_the_unflagged_campaigns_the_existing_order_is_kept(env, loop, now, tmp_path):
    put(env, FLAGGED, 95.0)
    put(env, GOOD, 70.0)
    put(env, OTHER, 30.0)
    ids = {
        "f1": clip(env, tmp_path, FLAGGED, "a", 99.0), "f2": clip(env, tmp_path, FLAGGED, "b", 50.0),
        "g1": clip(env, tmp_path, GOOD, "a", 88.0), "g2": clip(env, tmp_path, GOOD, "b", 61.0),
        "o1": clip(env, tmp_path, OTHER, "a", 92.0), "o2": clip(env, tmp_path, OTHER, "b", 45.0),
    }
    baseline = order(env, loop, now)
    assert sorted(baseline) == sorted(ids.values()), f"setup: all six clips are eligible without a flag: {baseline}"
    restore(env, ids.values())

    flag(env, FLAGGED)
    with_flag = order(env, loop, now)
    flagged = {ids["f1"], ids["f2"]}
    expected = [c for c in baseline if c not in flagged]
    assert with_flag == expected, f"baseline {baseline}, with the flag {with_flag}, expected {expected}"


def test_the_preference_holds_for_the_youtube_account_too(env, loop, now, tmp_path):
    put(env, FLAGGED, 90.0)
    put(env, GOOD, 40.0)
    clip(env, tmp_path, FLAGGED, "a", 95.0, platform="youtube")
    low = clip(env, tmp_path, GOOD, "a", 60.0, platform="youtube")
    flag(env, FLAGGED)
    res = first_pick(env, loop, now, account="yt1")
    assert res["action"] == "would_post" and res["clip"] == low, res


def test_a_flag_of_another_campaign_changes_nothing_for_these_two(env, loop, now, tmp_path):
    put(env, FLAGGED, 90.0)
    put(env, GOOD, 40.0)
    put(env, OTHER, 10.0)
    high = clip(env, tmp_path, FLAGGED, "a", 95.0)
    low = clip(env, tmp_path, GOOD, "a", 60.0)
    flag(env, OTHER)  # a flag on a campaign that has no clips here
    assert order(env, loop, now) == [high, low]


@pytest.mark.parametrize("days, demoted", [(6, True), (8, False), (30, False)])
def test_a_flag_changes_the_post_order_only_while_it_is_live(env, loop, now, tmp_path, days, demoted):
    put(env, FLAGGED, 90.0)
    put(env, GOOD, 40.0)
    high = clip(env, tmp_path, FLAGGED, "a", 95.0)
    low = clip(env, tmp_path, GOOD, "a", 60.0)
    flag(env, FLAGGED, age=timedelta(days=days))
    assert order(env, loop, now) == ([low] if demoted else [high, low])


# ================================================================================================================
# 5. heavy picker
# ================================================================================================================
def work_world(env, flagged_score: float = 90.0, good_score: float = 40.0, sources: bool = True):
    put(env, FLAGGED, flagged_score, status="joined")
    put(env, GOOD, good_score, status="joined")
    if sources:
        add_sources(env, FLAGGED, 1)
        add_sources(env, GOOD, 1)


def picked_campaign(job) -> str:
    assert job is not None, "the picker found nothing to do"
    kind, payload = job
    if kind == "clip":
        return payload[1].id
    assert kind == "fetch", job
    return payload.id


def test_the_picker_works_on_the_unflagged_campaign_before_the_flagged_one(env, loop, now):
    work_world(env)
    assert picked_campaign(loop.pick_heavy_job(env.conn, env.cfg, now)) == FLAGGED, \
        "setup: the higher ranked campaign is picked when nothing is flagged"
    flag(env, FLAGGED)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job[0] == "clip" and picked_campaign(job) == GOOD, f"a flagged campaign is not worked on: {job}"


def test_the_picker_picks_nothing_when_the_flagged_campaign_has_the_only_work(env, loop, now):
    put(env, FLAGGED, 90.0, status="joined")
    add_sources(env, FLAGGED, 1)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "clip" and picked_campaign(job) == FLAGGED, "setup: without a flag it is clipped"
    flag(env, FLAGGED)
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None, "a blocked campaign is never worked on"


def test_a_fetch_goes_to_the_unflagged_campaign_first_too(env, loop, now):
    work_world(env, sources=False)
    assert picked_campaign(loop.pick_heavy_job(env.conn, env.cfg, now)) == FLAGGED, "setup: higher ranked fetched first"
    flag(env, FLAGGED)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "fetch" and picked_campaign(job) == GOOD, job


def test_inside_the_unflagged_group_the_picker_keeps_its_order(env, loop, now):
    put(env, FLAGGED, 95.0, status="joined")
    put(env, GOOD, 40.0, status="joined")
    put(env, OTHER, 70.0, status="joined")
    for cid in (FLAGGED, GOOD, OTHER):
        add_sources(env, cid, 1)
    assert picked_campaign(loop.pick_heavy_job(env.conn, env.cfg, now)) == FLAGGED
    flag(env, FLAGGED)
    assert picked_campaign(loop.pick_heavy_job(env.conn, env.cfg, now)) == OTHER, "the higher ranked unflagged one"


@pytest.mark.parametrize("days, demoted", [(6, True), (8, False), (30, False)])
def test_a_flag_changes_the_picker_only_while_it_is_live(env, loop, now, days, demoted):
    work_world(env)
    flag(env, FLAGGED, age=timedelta(days=days))
    assert picked_campaign(loop.pick_heavy_job(env.conn, env.cfg, now)) == (GOOD if demoted else FLAGGED)
