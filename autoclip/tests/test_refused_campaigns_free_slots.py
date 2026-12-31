"""Refused campaigns must not hold work-order slots (ROUND-SPEC.md, points 1 to 6).

Written from the round specification and the public contract only: autoclip.loop (work_order, report_order,
pick_heavy_job, campaign_block), autoclip.remote.tick (through the `world` fixture) and the log events of the loop.
Nothing here reads the implementation.

Situations simulated (all with real inputs the product understands, no stubbed campaign_block):
  * a lane whose seven best scored campaigns are all refused for a requirement, and an eighth that is fine;
  * two lanes (an instagram one and a youtube one) where only one is full of refused campaigns;
  * refusals by brief wording (account-age minimum, official sound, dedicated account), by a music campaign and by the
    live required sound flag;
  * campaigns that are only temporarily blocked ("rules link not read", "member rules not read"): they keep a slot;
  * a joined refused campaign ranked far down: still noted once, never worked.

Lanes: the picker's lanes are niches (the lane of a podcast campaign is "music", the lane of a gaming campaign is
"gaming"). The test fleet has an instagram and a youtube account in each of the two niches, so a campaign fits the
lane of its niche whatever platform it pays. Two lanes are filled separately with a podcast and a gaming title.

Assumptions where the spec is open (marked ASSUMPTION where used):
  * the first element of a work_order tuple identifies the lane (a niche name such as "music" or "gaming");
  * `report_order(conn, cfg, now)[0]` is the list of campaigns (or of work_order tuples) of the picker's order, as
    docs/RESEARCH.md 6.1 describes it;
  * the default top_n_campaigns is 5 (spec, Background).
"""
from __future__ import annotations

import importlib
from datetime import timedelta

import pytest

from conftest import iso, make_campaign
from loopkit import loop_accounts, neutralize_stages, pick_campaign, utcnow  # utcnow installs the fixed midday clock
from nichekit import CAMPAIGNS, fleet
from test_join_gate_nospeech import add_sources, job_cid, kv_set, use_settings
from test_remote_visibility import world  # noqa: F401  (pytest fixture)
from test_requirements_check import warn_events

USES_MEMBER_RULES = True  # conftest: this module gets the real memberrules.needed (a joined campaign needs its member text)

BASE_BRIEF = "Clip the best moments of the podcast episode and add captions."
FAR_END = "2027-06-30T00:00:00+00:00"
EMIRU = "https://reachclipping.com/Emiru"
IG = ["instagram"]
YT = ["youtube"]
BOTH = ["instagram", "youtube"]
MEMBER_CLEAN = ("Marathon Symbiosis Game Clipping Earn $1.80 per 1,000 verified views clipping official Bungie footage. "
                "Creator requirements: 1 requirement. Post your clips on TikTok, Instagram Reels or YouTube Shorts. "
                "Footage is linked below. Payments are made every Friday for approved clips.")

# how a campaign gets refused for good: name -> (extra brief text, kind, expected campaign_block reason or prefix)
PERMANENT = {
    "account_age": (" Account must be at least 30 days old.", "clipping", "requirements: account_minimum"),
    "sound_text": (" Official sound at 100% volume.", "clipping", "requirements: required_sound"),
    "dedicated": (" Post on a dedicated account.", "clipping", "requirements: dedicated_account"),
    "music": ("", "music", "requirements: music_campaign"),
    "flag": ("", "clipping", "required sound"),
}
# how a campaign is only blocked for now (the page was not read yet)
TEMPORARY = {
    "link": (f" Rules: {EMIRU}", "clipping", "rules link not read"),
    "member": ("", "clipping", "member rules not read"),
}
PERMANENT_IDS = list(PERMANENT)


# ----------------------------------------------------------------------------------------------------------------
# the world
# ----------------------------------------------------------------------------------------------------------------
@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def now():
    return utcnow()


@pytest.fixture
def env(make_env, monkeypatch, public):
    """Instagram and youtube accounts in the music and the gaming niche; default settings (top_n_campaigns is 5)."""
    public.result = False
    e = make_env(fleet())
    neutralize_stages(monkeypatch)
    return e


def add(env, loop, cid: str, score: float, *, platforms=IG, status: str = "open", refuse: str | None = None,
        ends_at: str = FAR_END, source: str = "contentrewards", lane: str = "music"):
    """A live podcast ("music" lane) or gaming campaign scored `score`. `refuse` names a PERMANENT or TEMPORARY way of blocking it; the setup
    asserts that campaign_block really says so, so every test starts from a refusal the product itself reports."""
    table = {**PERMANENT, **TEMPORARY}
    extra, kind, _expected = table[refuse] if refuse else ("", "clipping", None)
    title, brief = (f"Podcast Show {cid}", BASE_BRIEF) if lane == "music" else (
        f"{CAMPAIGNS['play3'][0]} {cid}", CAMPAIGNS["play3"][2])
    c = make_campaign(id=cid, source=source, url=f"https://www.contentrewards.example/c/{cid}",
                      title=title, kind=kind, brief_text=(brief + extra).strip(),
                      platforms=list(platforms), cpm_by_platform={p: 3.0 for p in platforms},
                      score=float(score), ends_at=ends_at)
    pick_campaign(env, c, status=status)
    env.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (float(score), cid))
    env.conn.commit()
    if refuse == "flag":
        kv_set(env, f"requires_sound:{cid}", iso(utcnow() - timedelta(hours=2)))
    if status == "joined" and refuse != "member":
        from autoclip import memberrules

        memberrules.store(env.conn, cid, MEMBER_CLEAN, utcnow())
    if refuse is not None:
        from autoclip import db

        reason = loop.campaign_block(env.conn, db.get_campaign(env.conn, cid), utcnow())
        assert reason is not None and reason.startswith(table[refuse][2]), (cid, refuse, reason)
    return c


def refused_run(env, loop, n: int, top: float = 95.0, refuse: str = "account_age", platforms=IG, status: str = "open",
                prefix: str = "cr-bad", lane: str = "music") -> list[str]:
    """n refused campaigns scored top, top-1, top-2 ... (all above the fine ones the tests add)."""
    ids = []
    for i in range(n):
        cid = f"{prefix}{i}"
        add(env, loop, cid, top - i, platforms=platforms, refuse=refuse, status=status, lane=lane)
        ids.append(cid)
    return ids


def order(env, loop, now, **kw):
    return loop.work_order(env.conn, env.cfg, now, **kw)


def lanes(items) -> dict:
    """lane -> [(rank, campaign id)] in the order the tuples come back."""
    out: dict = {}
    for lane, rank, c in items:
        out.setdefault(repr(lane), []).append((rank, c.id))
    return out


def ids(items) -> list[str]:
    return [c.id for _lane, _rank, c in items]


def report_ids(env, loop, now) -> list[str]:
    """ASSUMPTION: report_order(...)[0] is the picker's campaign list (campaigns or work_order tuples)."""
    first = loop.report_order(env.conn, env.cfg, now)[0]
    out = []
    for it in first:
        c = it[-1] if isinstance(it, (tuple, list)) else it
        out.append(c.id)
    return out


# ================================================================================================================
# 1. refused campaigns take no rank and are not returned
# ================================================================================================================
def test_seven_refused_best_scored_campaigns_do_not_hide_the_eighth_that_is_fine(env, loop, now):
    bad = refused_run(env, loop, 7)
    add(env, loop, "cr-fine", 40.0)
    got = order(env, loop, now)
    assert ids(got) == ["cr-fine"], got
    assert got[0][1] == 0, "the fine campaign gets rank 0 of its lane"
    assert not set(bad) & set(ids(got))


@pytest.mark.parametrize("refuse", PERMANENT_IDS)
def test_each_kind_of_permanent_refusal_frees_its_slot(env, loop, now, refuse):
    bad = refused_run(env, loop, 5, refuse=refuse)
    fine = [add(env, loop, f"cr-fine{i}", 50.0 - i).id for i in range(3)]
    got = order(env, loop, now)
    assert ids(got) == fine, f"{refuse}: the five refused ones must not hold the five slots; got {ids(got)} / {bad}"
    assert [r for _l, r, _c in got] == [0, 1, 2]


def test_a_refused_campaign_in_the_middle_of_the_scores_is_skipped_and_the_rest_keep_their_order(env, loop, now):
    add(env, loop, "cr-a", 90.0)
    add(env, loop, "cr-x", 80.0, refuse="account_age")
    add(env, loop, "cr-b", 70.0)
    add(env, loop, "cr-y", 60.0, refuse="flag")
    add(env, loop, "cr-c", 50.0)
    got = order(env, loop, now)
    assert [(r, c.id) for _l, r, c in got] == [(0, "cr-a"), (1, "cr-b"), (2, "cr-c")]


def test_the_lane_fills_its_slots_with_the_best_campaigns_that_are_not_refused(env, loop, now):
    use_settings(env, top_n_campaigns=3)
    refused_run(env, loop, 4)
    fine = [add(env, loop, f"cr-fine{i}", 60.0 - 5 * i).id for i in range(5)]
    got = order(env, loop, now)
    assert [(r, c.id) for _l, r, c in got] == [(0, fine[0]), (1, fine[1]), (2, fine[2])], "ranks 0..top_n-1, best first"


def test_with_the_default_setting_a_lane_still_holds_five_campaigns_after_the_refused_ones_are_dropped(env, loop, now):
    refused_run(env, loop, 3)
    fine = [add(env, loop, f"cr-fine{i}", 60.0 - 3 * i).id for i in range(8)]
    got = order(env, loop, now)
    assert ids(got) == fine[:5], "default top_n_campaigns is 5"
    assert [r for _l, r, _c in got] == [0, 1, 2, 3, 4]


def test_a_joined_refused_campaign_ranked_far_down_is_not_in_the_order_and_frees_a_slot(env, loop, now):
    use_settings(env, top_n_campaigns=4)
    fine = [add(env, loop, f"cr-fine{i}", 90.0 - 10 * i, status="joined").id for i in range(4)]
    add(env, loop, "cr-low-bad", 20.0, status="joined", refuse="account_age")
    add(env, loop, "cr-mid", 10.0)
    got = order(env, loop, now)
    assert "cr-low-bad" not in ids(got)
    assert ids(got) == fine, "the refused one sat below the cut; the order of the others is untouched"
    # the same refused campaign scored above the cut must not push the fourth fine one out
    env.conn.execute("UPDATE campaigns SET score=95 WHERE id='cr-low-bad'")
    env.conn.commit()
    assert ids(order(env, loop, now)) == fine


def test_two_lanes_where_only_one_is_full_of_refused_campaigns_each_keeps_its_own_best(env, loop, now):
    refused_run(env, loop, 6, top=95.0, lane="music")
    music_fine = [add(env, loop, f"cr-m{i}", 60.0 - 10 * i, lane="music").id for i in range(3)]
    gaming_fine = [add(env, loop, f"cr-g{i}", 80.0 - 25 * i, lane="gaming").id for i in range(3)]
    got = order(env, loop, now)
    by_lane = lanes(got)
    assert sorted(by_lane) == ["'gaming'", "'music'"], by_lane
    assert by_lane["'music'"] == list(zip([0, 1, 2], music_fine)), by_lane
    assert by_lane["'gaming'"] == list(zip([0, 1, 2], gaming_fine)), by_lane
    # the lanes stay interleaved: every lane's rank 0, then every lane's rank 1, ...
    assert [r for _l, r, _c in got] == [0, 0, 1, 1, 2, 2]
    assert not any(c.startswith("cr-bad") for c in ids(got))


def test_refused_campaigns_of_both_lanes_free_both_lanes(env, loop, now):
    refused_run(env, loop, 6, top=95.0, lane="music")
    refused_run(env, loop, 6, top=94.0, lane="gaming", prefix="cr-gbad")
    add(env, loop, "cr-m", 10.0, lane="music")
    add(env, loop, "cr-g", 5.0, lane="gaming")
    got = order(env, loop, now)
    assert sorted(ids(got)) == ["cr-g", "cr-m"] and [r for _l, r, _c in got] == [0, 0]


def test_a_campaign_that_pays_both_platforms_is_listed_once_and_the_refused_ones_free_its_slot(env, loop, now):
    bad = refused_run(env, loop, 6, platforms=BOTH)
    add(env, loop, "cr-fine", 30.0, platforms=BOTH)
    got = order(env, loop, now)
    assert ids(got) == ["cr-fine"]
    assert not set(bad) & set(ids(got))


def test_every_returned_item_is_a_lane_rank_campaign_tuple(env, loop, now):
    add(env, loop, "cr-fine", 10.0)
    got = order(env, loop, now)
    assert got and all(isinstance(t, tuple) and len(t) == 3 for t in got)
    for _lane, rank, c in got:
        assert isinstance(rank, int) and c.id == "cr-fine"


# ================================================================================================================
# 2. temporary reasons keep their slot exactly as today
# ================================================================================================================
def test_campaigns_with_an_unread_rule_link_or_unread_member_rules_keep_their_rank(env, loop, now):
    add(env, loop, "cr-link", 95.0, refuse="link")
    add(env, loop, "cr-member", 90.0, status="joined", refuse="member")
    fine = [add(env, loop, f"cr-fine{i}", 60.0 - 5 * i).id for i in range(5)]
    got = order(env, loop, now)
    assert [(r, c.id) for _l, r, c in got] == [(0, "cr-link"), (1, "cr-member"), (2, fine[0]), (3, fine[1]), (4, fine[2])]


def test_temporarily_blocked_campaigns_hold_slots_while_permanently_refused_ones_do_not(env, loop, now):
    add(env, loop, "cr-link", 95.0, refuse="link")
    add(env, loop, "cr-bad", 92.0, refuse="account_age")
    add(env, loop, "cr-member", 90.0, status="joined", refuse="member")
    add(env, loop, "cr-bad2", 88.0, refuse="flag")
    fine = [add(env, loop, f"cr-fine{i}", 60.0 - 5 * i).id for i in range(6)]
    got = order(env, loop, now)
    assert ids(got) == ["cr-link", "cr-member", *fine[:3]], ids(got)
    assert [r for _l, r, _c in got] == [0, 1, 2, 3, 4]


def test_five_temporarily_blocked_campaigns_fill_the_lane_and_push_the_fine_one_out(env, loop, now):
    """The temporary reasons are untouched: a lane full of unread pages still has no room for the sixth."""
    temps = [add(env, loop, f"cr-link{i}", 95.0 - i, refuse="link").id for i in range(5)]
    add(env, loop, "cr-fine", 10.0)
    assert ids(order(env, loop, now)) == temps


# ================================================================================================================
# 3. everything else about work_order is unchanged
# ================================================================================================================
def test_ended_zero_scored_and_not_live_campaigns_stay_out_and_do_not_disturb_the_rest(env, loop, now):
    add(env, loop, "cr-ended", 99.0, ends_at="2026-11-01T00:00:00+00:00")
    add(env, loop, "cr-zero", 0.0)
    add(env, loop, "cr-done", 98.0, status="done")
    add(env, loop, "cr-gated", 97.0, status="gated")
    add(env, loop, "cr-fine", 50.0)
    assert ids(order(env, loop, now)) == ["cr-fine"]


def test_the_platform_filter_still_drops_a_campaign_no_account_can_post(make_env, monkeypatch, public, loop, now):
    public.result = False
    e = make_env([a for a in loop_accounts() if a["platform"] == "instagram"])
    neutralize_stages(monkeypatch)
    add(e, loop, "cr-ig", 50.0, platforms=IG)
    add(e, loop, "cr-yt", 60.0, platforms=YT)
    assert ids(order(e, loop, now)) == ["cr-ig"]


def test_no_account_filter_still_lists_the_campaign_of_a_platform_nobody_posts_to(make_env, monkeypatch, public, loop, now):
    public.result = False
    e = make_env([a for a in loop_accounts() if a["platform"] == "instagram"])
    neutralize_stages(monkeypatch)
    add(e, loop, "cr-ig", 50.0, platforms=IG)
    add(e, loop, "cr-yt", 60.0, platforms=YT)
    got = ids(order(e, loop, now, no_account_filter=True))
    assert "cr-ig" in got and "cr-yt" in got, got


def test_no_account_filter_does_not_bring_refused_campaigns_back(env, loop, now):
    bad = refused_run(env, loop, 3)
    add(env, loop, "cr-fine", 40.0)
    got = ids(order(env, loop, now, no_account_filter=True))
    assert "cr-fine" in got and not set(bad) & set(got), got


def test_an_empty_account_list_with_no_account_filter_still_sees_every_live_campaign(env, loop, now):
    bad = refused_run(env, loop, 7)
    add(env, loop, "cr-fine", 40.0)
    got = ids(order(env, loop, now, accounts=[], no_account_filter=True))
    assert got == ["cr-fine"], (got, bad)


# ================================================================================================================
# 4.1 the picker reaches the fine campaign
# ================================================================================================================
@pytest.mark.parametrize("refuse", PERMANENT_IDS)
def test_more_refused_campaigns_than_slots_do_not_stop_the_picker_from_joining_the_fine_one(env, loop, now, refuse):
    refused_run(env, loop, 7, refuse=refuse)
    add(env, loop, "cr-fine", 40.0)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-fine", job


@pytest.mark.parametrize("status", ["open", "picked", "joined"])
def test_the_refused_campaigns_may_be_in_any_working_status(env, loop, now, status):
    refused_run(env, loop, 7, status=status)
    add(env, loop, "cr-fine", 40.0)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-fine", job


def test_the_picker_does_what_it_does_without_the_refused_campaigns(env, loop, now):
    """Control for the two tests above: the same fine campaign alone is joined, so 'join' is the right answer."""
    add(env, loop, "cr-fine", 40.0)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-fine"


def test_a_fine_joined_campaign_without_footage_is_fetched_behind_seven_refused_ones(env, loop, now):
    refused_run(env, loop, 7)
    add(env, loop, "cr-fine", 40.0, status="joined")
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "fetch" and job_cid(job) == "cr-fine", job


def test_a_fine_joined_campaign_with_footage_is_clipped_behind_seven_refused_ones(env, loop, now):
    refused_run(env, loop, 7)
    add(env, loop, "cr-fine", 40.0, status="joined")
    add_sources(env, "cr-fine", 1)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "clip" and job_cid(job) == "cr-fine", job


def test_two_lanes_full_of_refused_campaigns_still_reach_their_fine_campaigns(env, loop, now):
    refused_run(env, loop, 7, lane="music")
    refused_run(env, loop, 7, lane="gaming", prefix="cr-gbad", top=90.0)
    add(env, loop, "cr-m-fine", 20.0, lane="music")
    add(env, loop, "cr-g-fine", 20.0, lane="gaming")
    first = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert first is not None and first[0] == "join" and job_cid(first) in {"cr-m-fine", "cr-g-fine"}, first


def test_the_fine_campaign_scored_behind_the_refused_ones_is_joined_before_the_one_scored_below_it(env, loop, now):
    refused_run(env, loop, 7)
    add(env, loop, "cr-better", 50.0)
    add(env, loop, "cr-worse", 40.0)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-better", job


# ================================================================================================================
# 4.2 a joined refused campaign is still noted, once
# ================================================================================================================
@pytest.mark.parametrize("refuse", PERMANENT_IDS)
def test_a_joined_refused_campaign_gets_one_warn_event_however_often_the_picker_runs(env, loop, now, refuse):
    add(env, loop, "cr-bad", 90.0, status="joined", refuse=refuse)
    add(env, loop, "cr-fine", 40.0)
    assert warn_events(env, "cr-bad") == []
    for _ in range(4):
        loop.pick_heavy_job(env.conn, env.cfg, now)
    (event,) = warn_events(env, "cr-bad")
    from autoclip import db

    reason = loop.campaign_block(env.conn, db.get_campaign(env.conn, "cr-bad"), now)
    assert event.get("reason") == reason, event
    assert warn_events(env, "cr-fine") == []


def test_several_joined_refused_campaigns_are_each_noted_once(env, loop, now):
    for i, refuse in enumerate(["account_age", "flag", "sound_text"]):
        add(env, loop, f"cr-bad{i}", 95.0 - i, status="joined", refuse=refuse)
    add(env, loop, "cr-fine", 50.0)
    for _ in range(3):
        loop.pick_heavy_job(env.conn, env.cfg, now)
    for i in range(3):
        assert len(warn_events(env, f"cr-bad{i}")) == 1, (i, warn_events(env, f"cr-bad{i}"))


def test_every_joined_refused_campaign_is_noted_once_even_the_ones_ranked_far_down(env, loop, now):
    """Spec 4.2: once per campaign ever, however many times the picker runs and regardless of its score position."""
    for i in range(7):
        add(env, loop, f"cr-top{i}", 95.0 - i, status="joined", refuse="account_age")
    add(env, loop, "cr-fine", 50.0)
    add(env, loop, "cr-low", 5.0, status="joined", refuse="flag")
    for _ in range(3):
        loop.pick_heavy_job(env.conn, env.cfg, now)
    for cid in [f"cr-top{i}" for i in range(7)] + ["cr-low"]:
        assert len(warn_events(env, cid)) == 1, (cid, warn_events(env, cid))


def test_a_refused_campaign_that_is_not_joined_gets_no_blocked_note(env, loop, now):
    add(env, loop, "cr-open-bad", 90.0, status="open", refuse="account_age")
    add(env, loop, "cr-picked-bad", 80.0, status="picked", refuse="account_age")
    add(env, loop, "cr-fine", 40.0)
    for _ in range(3):
        loop.pick_heavy_job(env.conn, env.cfg, now)
    assert warn_events(env, "cr-open-bad") == [] and warn_events(env, "cr-picked-bad") == []


def test_a_campaign_that_is_only_temporarily_blocked_is_noted_once_too(env, loop, now):
    """Unchanged: the note also covers the temporary reasons of a joined campaign."""
    add(env, loop, "cr-link", 90.0, status="joined", refuse="link")
    for _ in range(3):
        loop.pick_heavy_job(env.conn, env.cfg, now)
    (event,) = warn_events(env, "cr-link")
    assert str(event.get("reason", "")).startswith("rules link not read")


# ================================================================================================================
# 4.3 a refused campaign is never handed out
# ================================================================================================================
def test_refused_campaigns_are_never_a_join_fetch_or_clip_job(env, loop, now):
    add(env, loop, "cr-open-bad", 95.0, status="open", refuse="account_age")
    add(env, loop, "cr-nofootage-bad", 90.0, status="joined", refuse="sound_text")
    add(env, loop, "cr-footage-bad", 85.0, status="joined", refuse="flag")
    add_sources(env, "cr-footage-bad", 2)
    add(env, loop, "cr-music-bad", 80.0, status="open", refuse="music")
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None, "nothing but refused campaigns: nothing to do"


def test_beside_a_fine_campaign_the_refused_ones_are_never_the_job(env, loop, now):
    bad = refused_run(env, loop, 3, status="joined")
    for cid in bad:
        add_sources(env, cid, 1)
    refused_run(env, loop, 3, prefix="cr-openbad", status="open", refuse="dedicated")
    add(env, loop, "cr-fine", 40.0)
    jobs = []
    for _ in range(3):
        job = loop.pick_heavy_job(env.conn, env.cfg, now)
        jobs.append(None if job is None else (job[0], job_cid(job)))
    assert jobs and all(j is not None and j[1] == "cr-fine" for j in jobs), jobs


def test_a_refused_campaign_beside_a_fine_one_is_never_the_job(env, loop, now):
    add(env, loop, "cr-open-bad", 95.0, status="open", refuse="account_age")
    add(env, loop, "cr-join-bad", 90.0, status="joined", refuse="sound_text")
    add_sources(env, "cr-join-bad", 1)
    add(env, loop, "cr-fine", 40.0)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job_cid(job) == "cr-fine", job


def test_a_refused_joined_campaign_with_footage_is_never_clipped(env, loop, now):
    add(env, loop, "cr-bad", 90.0, status="joined", refuse="account_age")
    add_sources(env, "cr-bad", 3)
    for _ in range(3):
        assert loop.pick_heavy_job(env.conn, env.cfg, now) is None


# ================================================================================================================
# 5. report_order follows work_order
# ================================================================================================================
def test_the_report_order_has_no_permanently_refused_campaign_and_reaches_the_eighth(env, loop, now):
    bad = refused_run(env, loop, 7)
    add(env, loop, "cr-fine", 40.0)
    got = report_ids(env, loop, now)
    assert "cr-fine" in got, got
    assert not set(bad) & set(got), got


def test_the_report_order_is_the_same_campaigns_as_the_work_order(env, loop, now):
    refused_run(env, loop, 6, platforms=IG)
    for i in range(3):
        add(env, loop, f"cr-ig{i}", 60.0 - i, platforms=IG)
        add(env, loop, f"cr-yt{i}", 70.0 - i, platforms=YT)
    add(env, loop, "cr-link", 99.0, platforms=YT, refuse="link")
    assert report_ids(env, loop, now) == ids(order(env, loop, now))


# ================================================================================================================
# 6. the status report still lists the refused campaigns, with their reason
# ================================================================================================================
def test_the_status_report_still_shows_refused_campaigns_with_their_blocked_reason(world, loop):
    world.podcast("cr-bad-a", "Podcast Bad A", status="picked", brief=BASE_BRIEF + " Account must be at least 30 days old.", ends_at=FAR_END)
    world.podcast("cr-bad-b", "Podcast Bad B", status="picked", brief=BASE_BRIEF + " Official sound at 100% volume.",
                  ends_at=FAR_END)
    for i in range(5):
        world.podcast(f"cr-bad-{i}", f"Podcast Bad {i}", status="picked",
                      brief=BASE_BRIEF + " Post on a dedicated account.", ends_at=FAR_END)
    world.podcast("cr-fine", "Podcast Fine", status="picked", ends_at=FAR_END)
    got = {e["id"]: e["blocked"] for e in world.tick()["campaigns"]}
    assert got["cr-bad-a"] == "requirements: account_minimum"
    assert got["cr-bad-b"] == "requirements: required_sound"
    assert all(got[f"cr-bad-{i}"] == "requirements: dedicated_account" for i in range(5))
    assert got["cr-fine"] == ""


def test_the_status_report_lists_a_refused_campaign_even_though_the_work_order_does_not(world, loop):
    from test_remote_visibility import NOW

    world.podcast("cr-bad", "Podcast Bad", status="picked", brief=BASE_BRIEF + " Account must be at least 30 days old.", ends_at=FAR_END)
    world.env.conn.execute("UPDATE campaigns SET score=90 WHERE id='cr-bad'")
    world.podcast("cr-fine", "Podcast Fine", status="picked", ends_at=FAR_END)
    world.env.conn.execute("UPDATE campaigns SET score=40 WHERE id='cr-fine'")
    world.env.conn.commit()
    assert "cr-bad" not in ids(loop.work_order(world.env.conn, world.env.cfg, NOW)), "setup: the order drops it"
    entries = {e["id"]: e for e in world.tick()["campaigns"]}
    assert set(entries) >= {"cr-bad", "cr-fine"}
    assert entries["cr-bad"]["blocked"] == "requirements: account_minimum"


def test_a_follower_minimum_keeps_its_slot_and_refuses_only_accounts_below_it(env, loop, now):
    """CR12: a follower minimum never refuses the campaign; it refuses only accounts below the floor."""
    from autoclip import compliance, db, requirements

    c = make_campaign(
        id="cr-foll-1k",
        source="contentrewards",
        url="https://www.contentrewards.example/c/cr-foll-1k",
        title="Podcast Show cr-foll-1k",
        kind="clipping",
        brief_text=BASE_BRIEF + " Minimum 1,000 followers.",
        platforms=list(IG),
        cpm_by_platform={"instagram": 3.0},
        score=95.0,
        ends_at=FAR_END,
    )
    pick_campaign(env, c, status="open")
    env.conn.execute("UPDATE campaigns SET score=? WHERE id=?", (95.0, "cr-foll-1k"))
    env.conn.commit()
    stored = db.get_campaign(env.conn, "cr-foll-1k")
    assert requirements.follower_floor(stored.brief_text) == 1000
    assert loop.campaign_block(env.conn, stored, now) is None
    ig_acct = next(a for a in env.cfg.accounts if a.platform == "instagram" and "music" in (a.niche or ""))
    assert "min_followers_unmet:999<1000" in compliance.check_campaign_for_account(stored, ig_acct, follower_count=999)
    assert not any(
        r.startswith("min_followers_unmet:")
        for r in compliance.check_campaign_for_account(stored, ig_acct, follower_count=1000)
    )
    # Unknown follower count fails a floor > 1, and passes a floor of 1.
    assert "min_followers_unmet:0<1000" in compliance.check_campaign_for_account(stored, ig_acct, follower_count=0, conn=env.conn)
    c1 = make_campaign(
        id="cr-foll-1",
        source="contentrewards",
        url="https://www.contentrewards.example/c/cr-foll-1",
        title="Podcast Show cr-foll-1",
        kind="clipping",
        brief_text=BASE_BRIEF + " Minimum 1 followers.",
        platforms=list(IG),
        cpm_by_platform={"instagram": 3.0},
        score=90.0,
        ends_at=FAR_END,
    )
    assert not any(
        r.startswith("min_followers_unmet:")
        for r in compliance.check_campaign_for_account(c1, ig_acct, follower_count=0, conn=env.conn)
    )
    # Without an account meeting 1,000 followers, no fleet account in the music lane qualifies (SF6: why=compliance);
    # once ig_music reaches 1,000 followers, the campaign enters the work order.
    from test_work_order_frees_dead_slots import skip_events

    assert "cr-foll-1k" not in ids(order(env, loop, now))
    assert [e["why"] for e in skip_events(env, "cr-foll-1k")] == ["compliance"]
    db.kv_set(env.conn, f"account_followers:{ig_acct.id}", "1000")
    assert "cr-foll-1k" in ids(order(env, loop, now))
