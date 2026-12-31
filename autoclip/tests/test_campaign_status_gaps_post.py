"""The post stage and the hold: gaps found by mutation testing (ROUND-BEHAVIOURS.md statements 1, 5, 6, 7, 10, 12).

Written from the behaviour statements and the public names only (loop: post_stage, plan_posts, scan_clips,
no_clip_reason, campaign_paused; campaignstatus: record, latest, Reading; db.set_paused_flag). Nothing here reads a
function body under autoclip/src. The worlds, the scripted public pages and the posting spy are the ones of
test_campaign_paused.py (`w` is the world, `page` the scripted public pages, `w.spy` the social posting lane).
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import make_campaign  # noqa: F401
from selfimprovekit import needs_you_text
from test_campaign_paused import (  # noqa: F401  (fixtures and helpers re-exported on purpose)
    ACCEPTING_LINE,
    NOW,
    OTHER,
    OTHER_TITLE,
    PAUSED_LINE,
    SAVVY,
    SAVVY_TITLE,
    PublicPages,
    World,
    cs,
    env,
    live,
    log_records,
    need,
    notices,
    page,
    same_time,
    w,
    warning_events,
)

SCRIPTS_CAMPAIGN_STATUS = True  # conftest: this module scripts campaignstatus.read_public itself
UNKNOWN_EVENT = "campaign status unknown, clips held"


@pytest.fixture(autouse=True)
def _seam():
    need()


OTHER_SOURCES = ("whop", "clipster", "vyro")
WARNING_LEVELS = ("warn", "warning")  # the log writes the level of a warning as "warn" for some events and "warning" for others


@pytest.fixture
def other_sources_submit(monkeypatch):
    """Today only Content Rewards has a submitter, so a clip of another source is held with "no submitter". These tests
    are about the status check, so the other sources count as submittable (the pattern of test_marketplace_stop_holds_posts)."""
    import sys

    from autoclip import submit

    orig = submit.can_submit

    def wrapped(source: str) -> bool:
        if str(source or "").strip().lower() in OTHER_SOURCES:
            return True
        return orig(source)

    monkeypatch.setattr(submit, "can_submit", wrapped)
    for name, mod in list(sys.modules.items()):
        if mod is not None and (name == "autoclip" or name.startswith("autoclip.")):
            for attr, val in list(vars(mod).items()):
                if val is orig:
                    monkeypatch.setattr(mod, attr, wrapped)


def unknown_events(env, cid: str | None = None) -> list[dict]:
    return [r for r in log_records(env) if r.get("msg") == UNKNOWN_EVENT and (cid is None or r.get("campaign_id") == cid)]


def two_campaigns(w: World):
    """A (the better ranked, so the top pick) and B, one ready clip each."""
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    w.campaign(OTHER, OTHER_TITLE, 60.0)
    return w.clip(SAVVY, "ep12", 95.0), w.clip(OTHER, "ep40", 70.0)


# ================================================================================================================
# statement 1: an unreadable page and an old accepting reading
# ================================================================================================================
def test_s1_an_accepting_reading_7_hours_old_and_an_unreadable_page_post_the_other_campaign_only(w):
    a_clip, b_clip = two_campaigns(w)
    w.put(SAVVY, True, 7 * 60)
    w.page.down(SAVVY)
    w.page.accepting(OTHER)
    out = w.stage("ig1")
    assert out["action"] == "post", out
    assert w.spy.paths == [w.paths[b_clip]], "nothing is posted for the campaign whose status is unknown"
    assert w.posted_campaigns() == [OTHER]
    assert w.clip_status(a_clip) == "ready"
    events = unknown_events(w.env)
    assert len(events) == 1, events
    assert events[0].get("level") in WARNING_LEVELS, events[0]
    assert events[0].get("campaign_id") == SAVVY
    assert events[0].get("reason") == "status unknown"


@pytest.mark.parametrize("age_min", [5 * 60 + 59, 6 * 60, 6 * 60 + 1, 24 * 60])
def test_s1_the_stale_limit_with_the_event_that_goes_with_it(w, age_min):
    a_clip, b_clip = two_campaigns(w)
    w.put(SAVVY, True, age_min)
    w.page.down(SAVVY)
    w.page.accepting(OTHER)
    w.stage("ig1")
    assert w.posted_campaigns() == [OTHER]  # LI2: unknown intake holds at every prior reading age
    assert [e.get("campaign_id") for e in unknown_events(w.env)] == [SAVVY]  # LI2
    assert w.clip_status(a_clip) == "ready"  # LI2


def test_s1_no_reading_at_all_and_an_unreadable_page_is_held(w):
    a_clip, _b = two_campaigns(w)
    w.page.down(SAVVY)
    w.page.accepting(OTHER)
    w.stage("ig1")
    assert w.posted_campaigns() == [OTHER]
    assert w.clip_status(a_clip) == "ready"
    events = unknown_events(w.env)
    assert [(e.get("campaign_id"), e.get("reason")) for e in events] == [(SAVVY, "status unknown")]


@pytest.mark.parametrize("age_min", [0, 1, 30, 59, 60])
def test_s1_a_reading_up_to_60_minutes_old_is_trusted_and_the_page_is_not_read_at_all(w, age_min):
    a_clip, _b = two_campaigns(w)
    w.put(SAVVY, True, age_min)
    w.page.down(SAVVY)
    w.page.accepting(OTHER)
    out = w.stage("ig1")
    assert out["action"] == "post" and w.posted_campaigns() == [OTHER]  # LI1, LI2: live read required, unreadable holds
    assert w.page.calls.count(SAVVY) == 1, w.page.calls  # LI1
    assert w.clip_status(a_clip) == "ready"  # LI2
    assert [e.get("campaign_id") for e in unknown_events(w.env)] == [SAVVY]  # LI2


def test_s1_a_reading_61_minutes_old_makes_exactly_one_read(w):
    two_campaigns(w)
    w.put(SAVVY, True, 61)
    w.page.accepting(SAVVY)
    out = w.stage("ig1")
    assert out["action"] == "post" and w.posted_campaigns() == [SAVVY]
    assert w.page.calls.count(SAVVY) == 1, w.page.calls


def test_s1_a_reading_61_minutes_old_and_an_unreadable_page_makes_one_read_and_posts_on_the_old_reading(w):
    a_clip, _b = two_campaigns(w)
    w.put(SAVVY, True, 61)
    w.page.down(SAVVY)
    w.page.accepting(OTHER)
    out = w.stage("ig1")
    assert out["action"] == "post" and w.posted_campaigns() == [OTHER]  # LI2: unreadable page holds even with 61m reading
    assert w.page.calls.count(SAVVY) == 1, w.page.calls  # LI1, LI2
    assert w.clip_status(a_clip) == "ready"  # LI2
    assert [e.get("campaign_id") for e in unknown_events(w.env)] == [SAVVY]  # LI2


# ================================================================================================================
# statement 5: other sources are never status checked
# ================================================================================================================
def _link_vyro(w: World, account_id: str = "ig1", platform: str = "instagram", handle: str = "ig1_vyro") -> None:
    import json
    from autoclip.submit import vyro as submit_vyro

    for a in w.env.cfg.accounts:
        if a.id == account_id:
            a.handle = handle
    cfg_path = w.env.home / "accounts.yaml"
    if cfg_path.exists():
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        for a in raw.get("accounts", []):
            if a.get("id") == account_id:
                a["handle"] = handle
        cfg_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    submit_vyro.note_linked(
        w.env.conn,
        {"data": [{"platform": platform, "handle": handle, "status": {"id": "active"}}]},
    )


def _seed_other_source(w: World, source: str) -> None:
    import hashlib
    import json
    from pathlib import Path
    from autoclip import clipsterbrief, db

    over = {}
    if source == "clipster":
        over["score_factors"] = {"clipster_brief": clipsterbrief.snapshot([], complete=True)}
    camp = w.campaign("cl-1", "Podcast Moments Show", 90.0, source=source, **over)
    clip_id = w.clip("cl-1", "ep1", 90.0)
    if source == "clipster":
        mp4 = Path(w.paths[clip_id])
        ev = {
            "clipster_brief_revision": clipsterbrief.revision(camp),
            "clip_sha256": hashlib.sha256(mp4.read_bytes()).hexdigest(),
        }
        mp4.with_suffix(".evidence.json").write_text(json.dumps(ev), encoding="utf-8")
    elif source == "vyro":
        db.kv_set(w.env.conn, "approval_mode:vyro", "automatic")


@pytest.mark.parametrize("source", list(OTHER_SOURCES))
def test_s5_another_source_with_no_reading_posts_without_any_read_or_event(w, other_sources_submit, source):
    _seed_other_source(w, source)
    w.page.down("cl-1")            # read_public would raise if it were ever called
    if source == "vyro":
        # LK3-LK5: unlinked Vyro campaign is blocked without reading any Content Rewards page.
        blocked = w.stage("ig1")
        assert blocked["action"] == "skip", blocked
        assert w.page.calls == []
        _link_vyro(w)
    out = w.stage("ig1")
    assert out["action"] == "post" and w.posted_campaigns() == ["cl-1"], out
    assert w.page.calls == [], f"no public page read for a {source} campaign"
    assert unknown_events(w.env) == []
    assert warning_events(w.env) == [] and notices(w.env) == []
    assert cs.latest(w.env.conn, "cl-1") is None, "nothing is stored for another source"


@pytest.mark.parametrize("source", list(OTHER_SOURCES))
def test_s5_a_stored_not_accepting_reading_under_another_sources_id_does_not_hold_it(w, other_sources_submit, source):
    _seed_other_source(w, source)
    w.put("cl-1", False, 10, "Paused by the brand since Dec 15")
    if source == "vyro":
        _link_vyro(w)
    out = w.stage("ig1")
    assert out["action"] == "post" and w.posted_campaigns() == ["cl-1"], out
    assert w.page.calls == []
    assert unknown_events(w.env) == []


def test_s5_another_source_beside_a_held_content_rewards_campaign_still_posts(w, other_sources_submit):
    a_clip, _b = two_campaigns(w)
    w.campaign("cl-1", "Podcast Moments Show", 50.0, source="whop")
    w.clip("cl-1", "ep1", 60.0)
    w.put(SAVVY, False, 10)
    w.put(OTHER, False, 10)
    out = w.stage("ig1")
    assert out["action"] == "post" and w.posted_campaigns() == ["cl-1"], out
    assert w.page.calls == []


# ================================================================================================================
# statement 6: one read per campaign per pass
# ================================================================================================================
def two_clips_of_one_campaign(w: World):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    return w.clip(SAVVY, "ep1", 95.0), w.clip(SAVVY, "ep2", 90.0)


def test_s6_two_accounts_and_an_unreadable_page_read_the_campaign_once_and_neither_posts(w):
    two_clips_of_one_campaign(w)
    w.put(SAVVY, True, 7 * 60)
    w.page.down(SAVVY)
    out = w.loop.post_stage(w.env.conn, w.env.cfg, now=NOW)
    assert {e["account"] for e in out} == {"ig1", "ig2"}, out
    assert w.page.calls.count(SAVVY) == 1, w.page.calls
    assert w.posted_campaigns() == [] and w.spy.paths == []
    assert all(e["action"] != "post" for e in out), out


def test_s6_two_accounts_and_a_page_that_reads_accepting_read_the_campaign_once(w):
    two_clips_of_one_campaign(w)
    w.put(SAVVY, True, 2 * 60)
    w.page.accepting(SAVVY)
    out = w.loop.post_stage(w.env.conn, w.env.cfg, now=NOW)
    assert {e["account"] for e in out} >= {"ig1"}
    assert w.page.calls.count(SAVVY) == 1, w.page.calls
    assert w.posted_campaigns() and set(w.posted_campaigns()) == {SAVVY}


def test_s6_two_accounts_and_a_page_that_reads_paused_read_it_once_and_neither_posts(w):
    two_clips_of_one_campaign(w)
    w.put(SAVVY, True, 2 * 60)
    w.page.paused(SAVVY)
    w.loop.post_stage(w.env.conn, w.env.cfg, now=NOW)
    assert w.page.calls.count(SAVVY) == 1, w.page.calls
    assert w.posted_campaigns() == []
    assert len(warning_events(w.env, SAVVY)) == 1 and len(notices(w.env)) == 1


# ================================================================================================================
# statement 7: the join-time pause flag
# ================================================================================================================
FLAG_T = NOW - timedelta(hours=1)


def flagged_world(w: World, text: str = PAUSED_LINE, status: str = "joined"):
    from autoclip import db

    w.campaign(SAVVY, SAVVY_TITLE, 90.0, status=status)
    w.campaign(OTHER, OTHER_TITLE, 60.0)
    a_clip, b_clip = w.clip(SAVVY, "ep12", 95.0), w.clip(OTHER, "ep40", 70.0)
    db.set_paused_flag(w.env.conn, SAVVY, text, FLAG_T)
    return a_clip, b_clip


def hold_text(w: World):
    from autoclip import db

    return w.loop.campaign_paused(w.env.conn, db.get_campaign(w.env.conn, SAVVY), NOW)


def test_s7_an_accepting_reading_exactly_at_the_flag_time_lifts_the_hold_and_offers_the_clips(w):
    a_clip, _b = flagged_world(w)
    assert hold_text(w) == PAUSED_LINE, "setup: the flag alone holds a joined campaign"
    cs.record(w.env.conn, SAVVY, cs.Reading(accepting=True, reason=ACCEPTING_LINE, ts=FLAG_T))
    assert hold_text(w) is None
    assert str(w.plan()["ig1"]["clip"]) == a_clip


def test_s7_an_accepting_reading_one_second_older_than_the_flag_does_not_lift_it(w):
    _a, b_clip = flagged_world(w)
    cs.record(w.env.conn, SAVVY, cs.Reading(accepting=True, reason=ACCEPTING_LINE, ts=FLAG_T - timedelta(seconds=1)))
    assert hold_text(w) == PAUSED_LINE, "the hold text is the flag text"
    assert str(w.plan()["ig1"]["clip"]) == b_clip


def test_s7_an_accepting_reading_one_second_newer_than_the_flag_lifts_it(w):
    a_clip, _b = flagged_world(w)
    cs.record(w.env.conn, SAVVY, cs.Reading(accepting=True, reason=ACCEPTING_LINE, ts=FLAG_T + timedelta(seconds=1)))
    assert hold_text(w) is None
    assert str(w.plan()["ig1"]["clip"]) == a_clip


def test_s7_a_flag_without_text_holds_with_the_word_paused(w):
    _a, b_clip = flagged_world(w, text="")
    cs.record(w.env.conn, SAVVY, cs.Reading(accepting=True, reason=ACCEPTING_LINE, ts=FLAG_T - timedelta(seconds=1)))
    assert hold_text(w) == "paused"
    assert str(w.plan()["ig1"]["clip"]) == b_clip


@pytest.mark.parametrize("status", ["new", "open", "picked", "gated", "done"])
def test_s7_a_campaign_that_is_not_joined_is_not_held_by_the_flag(w, status):
    flagged_world(w, status=status)
    assert hold_text(w) is None


def test_s7_the_same_flag_holds_when_the_campaign_is_joined(w):
    flagged_world(w, status="joined")
    assert hold_text(w) == PAUSED_LINE


# ================================================================================================================
# statement 10: the reason shown for a hold
# ================================================================================================================
def test_s10_campaign_paused_returns_the_stored_reason_words_of_a_not_accepting_reading(w):
    from autoclip import db

    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    cs.record(w.env.conn, SAVVY, cs.Reading(accepting=False, reason="Out of budget since Dec 7", ts=NOW - timedelta(minutes=10)))
    assert w.loop.campaign_paused(w.env.conn, db.get_campaign(w.env.conn, SAVVY), NOW) == "Out of budget since Dec 7"


def test_s10_campaign_paused_with_an_empty_stored_reason_says_not_accepting(w):
    from autoclip import db

    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    cs.record(w.env.conn, SAVVY, cs.Reading(accepting=False, reason="", ts=NOW - timedelta(minutes=10)))
    assert w.loop.campaign_paused(w.env.conn, db.get_campaign(w.env.conn, SAVVY), NOW) == "not accepting"


def test_s10_campaign_paused_of_an_accepting_campaign_is_none(w):
    from autoclip import db

    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    assert w.loop.campaign_paused(w.env.conn, db.get_campaign(w.env.conn, SAVVY), NOW) is None
    cs.record(w.env.conn, SAVVY, cs.Reading(accepting=True, reason=ACCEPTING_LINE, ts=NOW - timedelta(minutes=10)))
    assert w.loop.campaign_paused(w.env.conn, db.get_campaign(w.env.conn, SAVVY), NOW) is None


def test_s10_the_flag_text_is_returned_whole(w):
    flagged_world(w, text="Paused by the brand since Dec 15, back soon")
    assert hold_text(w) == "Paused by the brand since Dec 15, back soon"


# ================================================================================================================
# statement 12: the count shown when held clips are all that is left
# ================================================================================================================
def account(w: World, account_id: str = "ig1"):
    return next(a for a in w.env.cfg.accounts if a.id == account_id)


def no_clip_text(w: World) -> str:
    _cands, stats = w.loop.scan_clips(w.env.conn, account(w), NOW, None, {"instagram"}, mark=False)
    return w.loop.no_clip_reason(account(w), stats)


@pytest.mark.parametrize("n", [1, 2, 3, 5])
def test_s12_held_clips_are_counted_in_the_no_clip_reason(w, n):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    for i in range(n):
        w.clip(SAVVY, f"ep{i}", 90.0 - i)
    w.put(SAVVY, False, 10)
    assert f"{n} held: campaign paused" in no_clip_text(w)


def test_s12_held_clips_of_two_campaigns_are_added_up(w):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    w.campaign(OTHER, OTHER_TITLE, 60.0)
    w.clip(SAVVY, "a", 90.0)
    w.clip(SAVVY, "b", 85.0)
    w.clip(OTHER, "c", 80.0)
    w.put(SAVVY, False, 10)
    w.put(OTHER, False, 10)
    assert "3 held: campaign paused" in no_clip_text(w)


def test_s12_the_post_stage_skip_carries_the_same_count(w):
    w.campaign(SAVVY, SAVVY_TITLE, 90.0)
    for i in range(3):
        w.clip(SAVVY, f"ep{i}", 90.0 - i)
    w.put(SAVVY, False, 10)
    out = w.stage("ig1")
    assert out["action"] == "skip" and "3 held: campaign paused" in str(out["reason"]), out


def test_s12_both_unknown_the_event_names_each_held_campaign_once(w):
    two_campaigns(w)
    w.put(SAVVY, True, 7 * 60)
    w.put(OTHER, True, 7 * 60)
    w.page.down(SAVVY)
    w.page.down(OTHER)
    out = w.stage("ig1")
    assert w.posted_campaigns() == [] and out["action"] == "skip"
    ids = sorted(e.get("campaign_id") for e in unknown_events(w.env))
    assert ids == sorted([SAVVY, OTHER]), ids
    assert {e.get("level") for e in unknown_events(w.env)} <= set(WARNING_LEVELS)
    assert {e.get("reason") for e in unknown_events(w.env)} == {"status unknown"}
