"""No posting while the marketplace cannot take the submission (spec-blocks.md, Part 2).

Written from the spec and the public contract only (autoclip.loop.scan_clips, loop.no_clip_reason, loop.post_stage,
loop.clip_allowed, loop.run, autoclip.remote.tick). Nothing here reads the implementation.

What the spec fixes, and how each part is checked:
  2.1 While the marketplace key of a campaign's source is stopped (source "contentrewards": key
      `marketplace:contentrewards`; a source with no marketplace stop is never held), the clips of that campaign are
      not picked for ANY account and never reach the poster. Checked on scan_clips, on the real post stage (dry run)
      and on a real one-pass loop with a spy at the post() boundary.
  2.2 scan_clips counts them in `marketplace_stopped` (not in `ready`), after the blocked-campaign rule and before the
      platform rules. no_clip_reason lists "N held: marketplace session stopped" FIRST in the bracket list; alone with
      ready 0 the text starts with "no ready clip for this account". A missing key counts as 0.
  2.3 The clips stay ready (not excluded, not changed) and are offered again as soon as the stop ends, by time or by a
      `resumed` event, with no restart.
  2.4 Held clips still count toward the clip buffer.
  2.5 post_plan (status) shows the same reason and stays read only.
  2.6 Clips of campaigns of other sources, and everything else in the post stage, behave as before.

Stops are created the way the bot creates them: a blocking event row for `marketplace:contentrewards`. Campaigns end in
2027 so liveness never depends on the date, and every held case has a control that is offered when there is no stop.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import timedelta

import pytest

from conftest import make_campaign
from loopkit import (install_post_spy, loop_accounts, neutralize_stages, pick_campaign, run_loop_once,  # noqa: F401
                     seed_ready_clip, utcnow)  # utcnow and run_loop_once also install the fixed midday clock
from test_join_gate_nospeech import use_settings
from test_remote_visibility import NOW, plan_of, world  # noqa: F401  (world is a pytest fixture)
from test_skipped_clip_reasons import (ACTIVE, BLOCKED_BRIEF, HEAD, NEW_KEYS, RAN_OUT, acct, attempts, camp, loop,  # noqa: F401
                                       new_counters, remove_file, stats_of)

MKT = "marketplace:contentrewards"
FAR = "2027-06-30T00:00:00+00:00"
BOTH = ["instagram", "youtube"]
HELD_WORDS = "held: marketplace session stopped"
BLOCK_KINDS = ["challenge", "captcha", "login_required", "action_block"]
HOURS = 48
EM_DASH = chr(0x2014)


# ----------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------
def cr(world, cid: str, platforms=None, **over):
    """A live (ends in 2027) picked contentrewards campaign."""
    over.setdefault("ends_at", FAR)
    return camp(world, cid, platforms=platforms, **over)


def other(world, cid: str, source: str = "whop", platforms=None, **over):
    """The same, from another source: no marketplace stop applies to it."""
    from autoclip import clipsterbrief, db
    from autoclip.submit import clipster as submit_clipster, vyro as submit_vyro

    over.setdefault("ends_at", FAR)
    if source == "vyro":
        db.kv_set(world.env.conn, "approval_mode:vyro", "automatic")
        for a in world.env.cfg.accounts:
            if not a.handle:
                a.handle = f"{a.id}_linked"
        submit_vyro.note_linked(
            world.env.conn,
            {
                "data": [
                    {
                        "id": f"sa-{a.id}",
                        "platform": a.platform,
                        "handle": a.handle,
                        "status": {"id": "active"},
                        "connectionType": "oauth",
                    }
                    for a in world.env.cfg.accounts
                ]
            },
        )
    elif source == "clipster":
        sf = dict(over.get("score_factors") or {})
        sf.setdefault("clipster_brief", clipsterbrief.snapshot([], complete=True))
        over["score_factors"] = sf
        for a in world.env.cfg.accounts:
            if not a.handle:
                a.handle = f"{a.id}_linked"
        submit_clipster._note_linked(
            world.env.conn,
            {
                "accounts": [
                    {"platform": a.platform, "username": a.handle, "status": "connected"}
                    for a in world.env.cfg.accounts
                ]
            },
        )
    return camp(world, cid, platforms=platforms, source=source, **over)


def _allow_whop(monkeypatch) -> None:
    """Treat 'whop' as a submittable source so tests of marketplace:contentrewards isolation stay focused."""
    from autoclip import submit

    orig = getattr(submit, "can_submit", None)
    if orig is None:
        return

    def wrapped(source: str) -> bool:
        if str(source or "").strip().lower() == "whop":
            return True
        return orig(source)

    monkeypatch.setattr(submit, "can_submit", wrapped)
    for name, mod in list(sys.modules.items()):
        if mod is not None and (name == "autoclip" or name.startswith("autoclip.")):
            for attr, val in list(vars(mod).items()):
                if val is orig:
                    monkeypatch.setattr(mod, attr, wrapped)


def stop_marketplace(world, ago: timedelta = timedelta(hours=2), kind: str = "login_required",
                     detail: str = "page showed sign in links"):
    when = NOW - ago
    world.env.seed.event(MKT, when, kind, detail)
    return when


def resume_marketplace(world, ago: timedelta = timedelta(minutes=30)):
    when = NOW - ago
    world.env.seed.event(MKT, when, "resumed", "owner signed in again")
    return when


def scan_at(world, loop, account_id: str = "ig1", now=NOW, active=ACTIVE, mark: bool = False, **extra):
    """A direct scan_clips call. `extra` carries block_hours=... (spec Clarification 1) when a test wants one."""
    return loop.scan_clips(world.env.conn, acct(world, account_id), now, None, set(active), mark=mark, **extra)


def cand_ids(cands) -> list[int]:
    """The clip ids among scan_clips candidates (each candidate carries a clip record)."""
    out = []
    for c in cands:
        rec = next(x for x in (c if isinstance(c, (tuple, list)) else (c,)) if hasattr(x, "campaign_id"))
        out.append(int(rec.id))
    return out


def set_score(world, clip_id: int, score: float) -> None:
    payload = json.loads(world.env.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])
    payload["score"] = float(score)
    world.env.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(payload), float(score), clip_id))
    world.env.conn.commit()


def clips_table(world) -> list[tuple]:
    return world.env.rows("SELECT * FROM clips ORDER BY id")


def status_of_clips(world) -> dict:
    return {int(r[0]): r[1] for r in world.env.rows("SELECT id, status FROM clips")}


# ================================================================================================================
# setup sanity
# ================================================================================================================
def test_setup_without_a_stop_the_clip_is_offered_and_the_new_counter_is_zero(world, loop):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    cands, stats = scan_at(world, loop)
    assert len(cands) == 1 and stats["ready"] == 1
    assert stats["marketplace_stopped"] == 0, "the counter exists and is 0 when nothing is stopped"


def test_the_marketplace_counter_is_an_integer_and_exists_with_nothing_on_the_shelf(world, loop):
    _c, stats = scan_at(world, loop)
    assert isinstance(stats["marketplace_stopped"], int) and not isinstance(stats["marketplace_stopped"], bool)
    assert stats["marketplace_stopped"] == 0


# ================================================================================================================
# 2.1 and 2.2: scan_clips holds the clips of a contentrewards campaign while the marketplace key is stopped
# ================================================================================================================
def test_a_clip_of_a_contentrewards_campaign_is_held_while_the_marketplace_is_stopped(world, loop):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    assert scan_at(world, loop)[1]["ready"] == 1, "control: offered before the stop"
    stop_marketplace(world)
    cands, stats = scan_at(world, loop)
    assert cands == [] and stats["ready"] == 0
    assert stats["marketplace_stopped"] == 1


@pytest.mark.parametrize("kind", BLOCK_KINDS)
def test_every_blocking_kind_of_the_marketplace_holds_the_clips(world, loop, kind):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    stop_marketplace(world, kind=kind)
    cands, stats = scan_at(world, loop)
    assert cands == [] and stats["marketplace_stopped"] == 1


def test_the_counter_counts_every_held_clip(world, loop):
    cr(world, "cr-a")
    for name in "abc":
        world.clip("cr-a", name)
    cr(world, "cr-b")
    world.clip("cr-b", "a")
    stop_marketplace(world)
    cands, stats = scan_at(world, loop)
    assert cands == [] and stats["ready"] == 0 and stats["marketplace_stopped"] == 4


def test_every_account_holds_the_clips_not_just_one(world, loop):
    cr(world, "cr-a", platforms=BOTH)
    world.clips_for_both("cr-a", "a")  # one instagram clip, one youtube clip
    for account in ("ig1", "yt1"):
        cands, stats = scan_at(world, loop, account)
        assert len(cands) >= 1 and stats["ready"] >= 1, f"control: {account} is offered something before the stop"
    stop_marketplace(world)
    for account in ("ig1", "yt1"):
        cands, stats = scan_at(world, loop, account)
        assert cands == [] and stats["ready"] == 0, account
        assert stats["marketplace_stopped"] == 2, f"{account} holds both clips, wherever they would have gone"


def test_the_stop_of_an_account_is_not_the_marketplace_stop(world, loop):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    world.env.seed.event("yt1", NOW - timedelta(hours=2), "challenge", "checkpoint")
    world.env.seed.event("ig_g", NOW - timedelta(hours=2), "action_block", "slow down")
    cands, stats = scan_at(world, loop, "ig1")
    assert len(cands) == 1 and stats["ready"] == 1 and stats["marketplace_stopped"] == 0


def test_a_clip_of_another_source_is_not_held_by_the_contentrewards_stop(world, loop, monkeypatch):
    _allow_whop(monkeypatch)
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    other(world, "wh-a")
    keep = world.clip("wh-a", "a")
    assert scan_at(world, loop)[1]["ready"] == 2, "control: both are on offer before the stop"
    stop_marketplace(world)
    cands, stats = scan_at(world, loop)
    assert stats["ready"] == 1 and stats["marketplace_stopped"] == 1
    assert cand_ids(cands) == [keep], "only the other source's clip is a candidate"


@pytest.mark.parametrize("source", ["whop", "vyro", "clipster"])
def test_no_other_source_is_ever_held(world, loop, source):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    other(world, "o-a", source=source)
    world.clip("o-a", "a")
    stop_marketplace(world)
    _c, stats = scan_at(world, loop)
    assert stats["marketplace_stopped"] == 1
    if source == "whop":
        assert stats["submit_unavailable"] == 1 and stats["ready"] == 0
    else:
        assert stats["submit_unavailable"] == 0 and stats["ready"] == 1


def test_the_detail_and_the_time_of_the_stop_do_not_matter_while_it_is_in_force(world, loop):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    stop_marketplace(world, ago=timedelta(hours=47), detail="")
    assert scan_at(world, loop)[1]["marketplace_stopped"] == 1


# ----------------------------------------------------------------------------------------------------------------
# the end of the stop, both ways, with no restart
# ----------------------------------------------------------------------------------------------------------------
def test_the_clip_is_held_up_to_the_last_second_of_the_stop_and_offered_from_its_end(world, loop):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    at = stop_marketplace(world, ago=timedelta(hours=1))
    until = at + timedelta(hours=HOURS)
    _c, stats = scan_at(world, loop, now=until - timedelta(seconds=1))
    assert stats["ready"] == 0 and stats["marketplace_stopped"] == 1, "one second before the end it is still held"
    for now in (until, until + timedelta(seconds=1), until + timedelta(hours=5)):
        cands, stats = scan_at(world, loop, now=now)
        assert len(cands) == 1 and stats["ready"] == 1 and stats["marketplace_stopped"] == 0, now


def test_the_same_connection_offers_the_clip_again_as_time_passes_without_a_restart(world, loop):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    at = stop_marketplace(world, ago=timedelta(hours=1))
    held = scan_at(world, loop, now=at + timedelta(hours=10))[1]
    freed = scan_at(world, loop, now=at + timedelta(hours=HOURS + 1))[1]
    held_again = scan_at(world, loop, now=at + timedelta(hours=11))[1]
    assert (held["ready"], freed["ready"], held_again["ready"]) == (0, 1, 0)


def test_a_resumed_event_frees_the_clips_at_once(world, loop):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    stop_marketplace(world, ago=timedelta(hours=10))
    assert scan_at(world, loop)[1]["marketplace_stopped"] == 1, "control: held before the resumed event"
    resume_marketplace(world, ago=timedelta(hours=1))
    cands, stats = scan_at(world, loop)
    assert len(cands) == 1 and stats["ready"] == 1 and stats["marketplace_stopped"] == 0


def test_a_resumed_event_written_while_the_loop_runs_frees_the_clips_on_the_next_scan(world, loop):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    stop_marketplace(world, ago=timedelta(hours=10))
    first = scan_at(world, loop)[1]
    world.env.seed.event(MKT, NOW - timedelta(minutes=1), "resumed", "from the remote desk")
    second = scan_at(world, loop)[1]
    assert (first["ready"], second["ready"]) == (0, 1)


def test_a_resumed_event_older_than_the_block_frees_nothing(world, loop):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    resume_marketplace(world, ago=timedelta(hours=11))
    stop_marketplace(world, ago=timedelta(hours=10))
    assert scan_at(world, loop)[1]["marketplace_stopped"] == 1


def test_a_resumed_event_for_an_account_does_not_free_the_marketplace_clips(world, loop):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    stop_marketplace(world, ago=timedelta(hours=10))
    world.env.seed.event("ig1", NOW - timedelta(hours=1), "resumed", "account only")
    assert scan_at(world, loop)[1]["marketplace_stopped"] == 1


def test_a_new_block_after_a_resume_holds_the_clips_again(world, loop):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    stop_marketplace(world, ago=timedelta(hours=20))
    resume_marketplace(world, ago=timedelta(hours=15))
    assert scan_at(world, loop)[1]["ready"] == 1, "control: freed in between"
    stop_marketplace(world, ago=timedelta(hours=2), kind="captcha")
    assert scan_at(world, loop)[1]["marketplace_stopped"] == 1


# ----------------------------------------------------------------------------------------------------------------
# 2.3: the clips stay ready, untouched
# ----------------------------------------------------------------------------------------------------------------
def test_scanning_while_held_leaves_every_clip_row_exactly_as_it_was(world, loop):
    cr(world, "cr-a")
    ids = [world.clip("cr-a", n) for n in "abc"]
    stop_marketplace(world)
    before, snap = clips_table(world), world.snapshot()
    scan_at(world, loop, mark=False)
    scan_at(world, loop, "yt1", mark=False)
    assert clips_table(world) == before
    assert world.snapshot() == snap
    assert set(status_of_clips(world).values()) == {"ready"} and set(status_of_clips(world)) == set(ids)


def test_scanning_with_mark_on_does_not_exclude_or_change_a_held_clip(world, loop):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    world.clip("cr-a", "b")
    stop_marketplace(world)
    before = clips_table(world)
    cands, stats = scan_at(world, loop, mark=True)
    assert cands == [] and stats["marketplace_stopped"] == 2, "setup: both clips are held"
    assert clips_table(world) == before, "held clips are neither excluded nor changed"


def test_held_clips_are_offered_again_after_the_stop_ends_and_were_never_changed(world, loop):
    cr(world, "cr-a")
    a = world.clip("cr-a", "a", score=70.0)
    b = world.clip("cr-a", "b", score=90.0)
    at = stop_marketplace(world, ago=timedelta(hours=1))
    before = clips_table(world)
    scan_at(world, loop, mark=True)
    assert clips_table(world) == before
    cands, stats = scan_at(world, loop, now=at + timedelta(hours=HOURS), mark=False)
    assert stats["ready"] == 2 and len(cands) == 2 and stats["marketplace_stopped"] == 0
    assert status_of_clips(world) == {a: "ready", b: "ready"}


def test_the_remote_status_still_counts_held_clips_as_ready(world):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    world.clip("cr-a", "b")
    stop_marketplace(world)
    st = world.tick()
    assert st["clips"]["ready"] == 2, "held is temporary: the clips are still ready"


# ----------------------------------------------------------------------------------------------------------------
# 2.2: precedence
# ----------------------------------------------------------------------------------------------------------------
def test_a_blocked_campaigns_clips_are_not_counted_as_held(world, loop):
    cr(world, "cr-blocked", brief=BLOCKED_BRIEF)
    world.clip("cr-blocked", "a")
    cr(world, "cr-ok")
    world.clip("cr-ok", "a")
    stop_marketplace(world)
    cands, stats = scan_at(world, loop)
    assert cands == [] and stats["ready"] == 0
    assert stats["marketplace_stopped"] == 1, "only the unblocked campaign's clip is held; the blocked one stays out"
    # control: without the block the second clip would be counted too
    world.env.conn.execute("UPDATE campaigns SET json=json_set(json, '$.brief_text', ?) WHERE id=?",
                           ("Clip the best moments of the podcast episode and add captions.", "cr-blocked"))
    world.env.conn.commit()
    assert scan_at(world, loop)[1]["marketplace_stopped"] == 2


def test_a_blocked_campaign_alone_leaves_the_counter_at_zero(world, loop):
    cr(world, "cr-blocked", brief=BLOCKED_BRIEF)
    world.clip("cr-blocked", "a")
    stop_marketplace(world)
    _c, stats = scan_at(world, loop)
    assert stats["marketplace_stopped"] == 0 and stats["ready"] == 0


def _wrong_platform(world, loop):
    cr(world, "cr-x", platforms=["youtube"])
    return world.clip("cr-x", "a", platform="youtube")


def _other_platform(world, loop):
    cr(world, "cr-x", platforms=BOTH)
    return world.clip("cr-x", "a", platform="youtube")


def _missing_file(world, loop):
    cr(world, "cr-x")
    cid = world.clip("cr-x", "a")
    remove_file(world, cid)
    return cid


def _attempts_used(world, loop):
    cr(world, "cr-x")
    cid = world.clip("cr-x", "a")
    attempts(world, cid, "ig1", loop.MAX_FAILS)
    return cid


@pytest.mark.parametrize("make, key", [(_wrong_platform, "wrong_platform"), (_other_platform, "other_platform"),
                                       (_missing_file, "missing_file"), (_attempts_used, "attempts_used")])
def test_the_marketplace_stop_comes_before_the_platform_rules(world, loop, make, key):
    make(world, loop)
    _c, stats = scan_at(world, loop)
    assert stats[key] == 1 and stats["marketplace_stopped"] == 0, f"control: without a stop it is {key}"
    stop_marketplace(world)
    _c, stats = scan_at(world, loop)
    assert stats["marketplace_stopped"] == 1, "with the stop it is held"
    assert stats[key] == 0, f"and no longer counted as {key}"
    assert all(stats[k] == 0 for k in NEW_KEYS), new_counters(stats)


def test_every_clip_is_counted_in_exactly_one_place_on_a_mixed_shelf(world, loop, monkeypatch):
    _allow_whop(monkeypatch)
    cr(world, "cr-yt", platforms=["youtube"])
    world.clip("cr-yt", "w1", platform="youtube")                                # held (would be wrong_platform)
    cr(world, "cr-both", platforms=BOTH)
    world.clip("cr-both", "o1", platform="youtube")                              # held (would be other_platform)
    world.clip("cr-both", "ok1", platform="instagram")                           # held
    other(world, "wh-a", platforms=["youtube"])
    world.clip("wh-a", "w1", platform="youtube")                                 # another source: wrong_platform
    other(world, "wh-b", platforms=BOTH)
    world.clip("wh-b", "ok1", platform="instagram")                              # another source: ready
    stop_marketplace(world)
    cands, stats = scan_at(world, loop)
    assert stats["marketplace_stopped"] == 3
    assert stats["wrong_platform"] == 1 and stats["other_platform"] == 0
    assert stats["ready"] == 1 and len(cands) == 1


def test_clips_that_are_not_ready_are_not_counted_as_held(world, loop):
    cr(world, "cr-a")
    cid = world.clip("cr-a", "a")
    stop_marketplace(world)
    assert scan_at(world, loop)[1]["marketplace_stopped"] == 1, "control: a ready clip is held"
    world.env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (cid,))
    world.env.conn.commit()
    assert scan_at(world, loop)[1]["marketplace_stopped"] == 0


def test_the_clips_of_a_campaign_that_has_ended_are_not_counted_as_held(world, loop):
    cr(world, "cr-live")
    world.clip("cr-live", "a")
    camp(world, "cr-over", ends_at=(NOW - timedelta(days=3)).isoformat())
    world.clip("cr-over", "a")
    stop_marketplace(world)
    assert scan_at(world, loop)[1]["marketplace_stopped"] == 1


def test_the_clips_of_a_campaign_the_post_stage_does_not_draw_from_are_not_counted_as_held(world, loop):
    cr(world, "cr-live")
    world.clip("cr-live", "a")
    cr(world, "cr-new", status="new")
    world.clip("cr-new", "a")
    stop_marketplace(world)
    assert scan_at(world, loop)[1]["marketplace_stopped"] == 1


# ================================================================================================================
# 2.2: the reason text
# ================================================================================================================
PIECE = "3 " + HELD_WORDS


def test_the_held_counter_alone_with_nothing_ready_says_no_ready_clip_for_this_account(world, loop):
    text = loop.no_clip_reason(acct(world), stats_of(marketplace_stopped=3))
    assert text.startswith(HEAD), text
    assert not text.startswith(RAN_OUT)
    assert PIECE in text, text


def test_the_wording_is_n_held_marketplace_session_stopped_for_any_n(world, loop):
    for n in (1, 2, 17):
        text = loop.no_clip_reason(acct(world), stats_of(marketplace_stopped=n))
        assert f"{n} {HELD_WORDS}" in text, text
    assert "0 " + HELD_WORDS not in loop.no_clip_reason(acct(world), stats_of(marketplace_stopped=0, wrong_platform=2))


def test_a_zero_counter_is_not_listed_and_the_old_text_is_unchanged(world, loop):
    zero = loop.no_clip_reason(acct(world), stats_of(marketplace_stopped=0))
    assert zero.startswith(RAN_OUT) and HELD_WORDS not in zero
    assert zero == loop.no_clip_reason(acct(world), stats_of())


def test_a_missing_key_counts_as_zero(world, loop):
    old = {"ready": 0, "other_niche": 0, "no_layer": 0, "duplicate": 0}
    text = loop.no_clip_reason(acct(world), old)
    assert text.startswith(RAN_OUT) and HELD_WORDS not in text
    only_older_new_keys = stats_of(wrong_platform=0, other_platform=0, missing_file=0, attempts_used=0)
    assert loop.no_clip_reason(acct(world), only_older_new_keys).startswith(RAN_OUT)


def test_the_held_piece_comes_first_in_the_bracket_list(world, loop):
    text = loop.no_clip_reason(acct(world), stats_of(marketplace_stopped=3, wrong_platform=5, other_platform=6,
                                                    missing_file=7, attempts_used=8, no_layer=11, duplicate=12))
    assert text.startswith(HEAD), text
    held = text.find(PIECE)
    assert held >= 0, text
    for later in ("5 for another platform only", "6 kept for another platform", "7 with a missing file",
                  "8 already tried 3 times here"):
        at = text.find(later)
        assert at >= 0, f"{later!r} missing from {text!r}"
        assert held < at, f"the held piece must come before {later!r}: {text}"
    for count in (r"\b11\b", r"\b12\b"):
        m = re.search(count, text)
        assert m and held < m.start(), f"and before the existing counters: {text}"
    # nothing sits between the opening bracket of the list and the held piece
    assert re.search(r"[(\[]\s*" + re.escape(PIECE), text), f"the held piece opens the list: {text}"


def test_the_held_piece_comes_first_even_with_only_one_other_counter(world, loop):
    text = loop.no_clip_reason(acct(world), stats_of(attempts_used=2, marketplace_stopped=4))
    assert text.find("4 " + HELD_WORDS) < text.find("2 already tried 3 times here"), text
    assert re.search(r"[(\[]\s*4 " + re.escape(HELD_WORDS), text), text


def test_the_other_pieces_keep_their_wording_next_to_the_held_one(world, loop):
    text = loop.no_clip_reason(acct(world), stats_of(marketplace_stopped=1, wrong_platform=4, missing_file=6))
    assert "1 " + HELD_WORDS in text and "4 for another platform only" in text and "6 with a missing file" in text
    assert "kept for another platform" not in text and "already tried" not in text


def test_with_a_ready_clip_the_niche_sentence_stays_and_the_held_piece_follows_it(world, loop):
    base = loop.no_clip_reason(acct(world), stats_of(ready=3, other_niche=7))
    both = loop.no_clip_reason(acct(world), stats_of(ready=3, other_niche=7, marketplace_stopped=2))
    assert not base.startswith(HEAD) and not both.startswith(HEAD)
    assert both.startswith(base.rstrip()), f"the niche sentence comes first, unchanged:\n{base}\n{both}"
    assert both.find("2 " + HELD_WORDS) >= len(base) - 1


def test_with_a_ready_clip_and_no_held_clip_the_text_is_exactly_as_today(world, loop):
    a = loop.no_clip_reason(acct(world), stats_of(ready=3, other_niche=7))
    b = loop.no_clip_reason(acct(world), stats_of(ready=3, other_niche=7, marketplace_stopped=0))
    assert a == b


def test_the_reason_text_never_holds_an_em_dash(world, loop):
    text = loop.no_clip_reason(acct(world), stats_of(marketplace_stopped=2, wrong_platform=1, other_platform=1,
                                                    missing_file=1, attempts_used=1, no_layer=1, duplicate=1))
    assert EM_DASH not in text


# ================================================================================================================
# 2.1, 2.2 and 2.5 end to end: the real post stage and the remote post plan
# ================================================================================================================
def test_the_real_post_stage_holds_the_clip_and_says_why(world):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    assert world.stage("ig1")["action"] == "would_post", "control: without the stop ig1 would post it"
    stop_marketplace(world)
    res = world.stage("ig1")
    assert res["action"] == "skip", res
    assert "no eligible clip" in res["reason"] and HEAD in res["reason"], res["reason"]
    assert "1 " + HELD_WORDS in res["reason"], res["reason"]
    assert RAN_OUT not in res["reason"]


def test_no_account_posts_a_held_campaigns_clip(world):
    cr(world, "cr-a", platforms=BOTH)
    world.clips_for_both("cr-a", "a")
    for account in ("ig1", "yt1"):
        assert world.stage(account)["action"] == "would_post", f"control: {account}"
    stop_marketplace(world)
    for account in ("ig1", "yt1"):
        res = world.stage(account)
        assert res["action"] == "skip" and HELD_WORDS in res["reason"], (account, res)


def test_the_post_plan_shows_the_same_reason_as_the_post_stage(world):
    cr(world, "cr-a", platforms=BOTH)
    world.clips_for_both("cr-a", "a")
    stop_marketplace(world)
    plan = plan_of(world.tick())
    for account in ("ig1", "yt1"):
        res = world.stage(account)
        assert plan[account]["action"] == "skip"
        assert plan[account]["reason"] == res["reason"] and HELD_WORDS in plan[account]["reason"]
        assert plan[account]["clip"] == "" and plan[account]["campaign"] == ""


def test_the_post_plan_and_the_post_stage_leave_the_database_alone_while_held(world):
    cr(world, "cr-a", platforms=BOTH)
    world.clips_for_both("cr-a", "a")
    stop_marketplace(world)
    before = world.snapshot()
    first = plan_of(world.tick())
    assert HELD_WORDS in first["ig1"]["reason"], "setup: the plan reports the hold"
    world.stage("ig1")
    world.stage("yt1")
    world.tick(now=NOW + timedelta(minutes=5))
    assert world.snapshot() == before
    assert set(status_of_clips(world).values()) == {"ready"}


def test_the_post_plan_would_post_again_the_moment_the_stop_ends_by_time(world):
    cr(world, "cr-a")
    clip = world.clip("cr-a", "a")
    at = stop_marketplace(world, ago=timedelta(hours=1))
    until = at + timedelta(hours=HOURS)
    held = plan_of(world.tick(now=until - timedelta(seconds=1)))["ig1"]
    assert held["action"] == "skip" and HELD_WORDS in held["reason"]
    free = plan_of(world.tick(now=until))["ig1"]
    assert free["action"] == "would_post" and str(free["clip"]) == str(clip) and free["reason"] == ""


def test_the_post_plan_would_post_again_the_moment_the_stop_ends_by_a_resumed_event(world):
    cr(world, "cr-a")
    clip = world.clip("cr-a", "a")
    stop_marketplace(world, ago=timedelta(hours=10))
    assert plan_of(world.tick())["ig1"]["action"] == "skip"
    resume_marketplace(world, ago=timedelta(minutes=1))
    e = plan_of(world.tick(now=NOW + timedelta(seconds=30)))["ig1"]
    assert e["action"] == "would_post" and str(e["clip"]) == str(clip)


def test_another_sources_clip_is_still_planned_while_the_contentrewards_clip_is_held(world, monkeypatch):
    _allow_whop(monkeypatch)
    cr(world, "cr-a")
    held = world.clip("cr-a", "a", score=99.0)
    other(world, "wh-a")
    keep = world.clip("wh-a", "a", score=50.0)
    assert str(world.stage("ig1")["clip"]) == str(held), "control: the better scored clip goes first without a stop"
    stop_marketplace(world)
    res = world.stage("ig1")
    assert res["action"] == "would_post" and str(res["clip"]) == str(keep), res
    e = plan_of(world.tick())["ig1"]
    assert e["action"] == "would_post" and str(e["clip"]) == str(keep)
    assert e["campaign"] == "Podcast wh-a"


def test_a_stop_of_the_account_itself_does_not_use_the_marketplace_wording(world):
    """2.6: the account's own stop is not the marketplace stop; the post stage keeps saying what it said."""
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    world.env.seed.event("ig1", NOW - timedelta(hours=2), "challenge", "checkpoint")
    res = world.stage("ig1")
    assert res["action"] == "skip" and HELD_WORDS not in res["reason"], res
    assert world.stage("yt1")["action"] in ("would_post", "skip")
    assert HELD_WORDS not in world.stage("yt1")["reason"]


# ================================================================================================================
# 2.4: held clips still count toward the clip buffer
# ================================================================================================================
def _clip_allowed(world, cid: str) -> bool:
    from autoclip import db, loop as loopmod

    c = db.get_campaign(world.env.conn, cid)
    assert c is not None
    return loopmod.clip_allowed(world.env.conn, world.env.cfg, c)


def test_a_full_lane_stays_full_while_its_clips_are_held(world):
    use_settings(world.env, clip_buffer=2)
    cr(world, "cr-buf", platforms=["instagram"])
    world.clip("cr-buf", "a")
    assert _clip_allowed(world, "cr-buf") is True, "control: one ready clip, buffer of two, room left"
    world.clip("cr-buf", "b")
    assert _clip_allowed(world, "cr-buf") is False, "control: two ready clips fill the lane"
    stop_marketplace(world)
    assert _clip_allowed(world, "cr-buf") is False, "held clips still count: the lane is still full"


def test_a_lane_with_room_keeps_its_room_while_a_clip_is_held(world):
    use_settings(world.env, clip_buffer=2)
    cr(world, "cr-buf", platforms=["instagram"])
    world.clip("cr-buf", "a")
    stop_marketplace(world)
    assert _clip_allowed(world, "cr-buf") is True, "one held clip is one ready clip of two: room is left"


def test_the_buffer_answer_is_the_same_with_and_without_the_stop(world):
    use_settings(world.env, clip_buffer=3)
    cr(world, "cr-buf", platforms=["instagram"])
    answers = []
    for n in range(1, 5):
        world.clip("cr-buf", f"c{n}")
        free = _clip_allowed(world, "cr-buf")
        world.env.seed.event(MKT, NOW - timedelta(hours=2), "login_required", "sign in")
        held = _clip_allowed(world, "cr-buf")
        world.env.conn.execute("DELETE FROM account_events")
        world.env.conn.commit()
        answers.append((n, free, held))
    assert all(f == h for _n, f, h in answers), answers
    assert [f for _n, f, _h in answers] == [True, True, False, False], "the lane fills at exactly clip_buffer"


# ================================================================================================================
# 2.1 and 2.6: a real post pass (loop.run once) with a spy where the poster is called
# ================================================================================================================
@pytest.fixture
def lenv(make_env, monkeypatch, public):
    public.result = False  # nothing may be submitted by accident
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    return e


def put_clip(env, tmp_path, cid: str, name: str, source: str = "contentrewards", score: float = 80.0,
             platform: str = "instagram"):
    """A live picked campaign of `source` with one ready clip (a real file). Returns (path, clip id)."""
    pick_campaign(env, make_campaign(id=cid, source=source, ends_at=FAR, platforms=["instagram", "youtube"],
                                     cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
                                     url=f"https://www.{source}.example/c/{cid}"))
    path = tmp_path / f"{cid}-{name}.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    clip_id = seed_ready_clip(env, campaign_id=cid, path=path, platform=platform)
    payload = json.loads(env.rows("SELECT json FROM clips WHERE id=?", (clip_id,))[0][0])
    payload.update(score=float(score), phash=f"ph-{cid}-{name}")
    env.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(payload), float(score), clip_id))
    env.conn.commit()
    return path, clip_id


def lstop(env, ago=timedelta(hours=2), kind="login_required"):
    from loopkit import utcnow as now_of

    when = now_of() - ago
    env.seed.event(MKT, when, kind, "page showed sign in links")
    return when


def test_setup_the_loop_posts_the_contentrewards_clip_when_nothing_is_stopped(lenv, tmp_path, monkeypatch):
    path, _ = put_clip(lenv, tmp_path, "cr-1", "a")
    spy = install_post_spy(monkeypatch)
    run_loop_once(lenv)
    assert [str(c["video_path"]) for c in spy.calls] == [str(path)], "control: the pass posts the clip"


def test_the_loop_posts_nothing_for_a_contentrewards_campaign_while_the_marketplace_is_stopped(
        lenv, tmp_path, monkeypatch):
    path, clip_id = put_clip(lenv, tmp_path, "cr-1", "a")
    lstop(lenv)
    spy = install_post_spy(monkeypatch)
    run_loop_once(lenv)
    assert spy.calls == [], "no account may publish a clip the marketplace cannot take"
    assert lenv.rows("SELECT * FROM posts") == []
    assert lenv.rows("SELECT status FROM clips WHERE id=?", (clip_id,)) == [("ready",)]


def test_a_second_pass_while_still_stopped_still_posts_nothing_and_changes_no_clip(lenv, tmp_path, monkeypatch):
    _path, clip_id = put_clip(lenv, tmp_path, "cr-1", "a")
    lstop(lenv)
    spy = install_post_spy(monkeypatch)
    run_loop_once(lenv)
    before = lenv.rows("SELECT * FROM clips ORDER BY id")
    run_loop_once(lenv)
    assert spy.calls == []
    assert lenv.rows("SELECT * FROM clips ORDER BY id") == before


def test_the_loop_posts_the_held_clip_after_a_resumed_event_without_a_restart(lenv, tmp_path, monkeypatch):
    from loopkit import utcnow as now_of

    path, _ = put_clip(lenv, tmp_path, "cr-1", "a")
    lstop(lenv, ago=timedelta(hours=10))
    spy = install_post_spy(monkeypatch)
    run_loop_once(lenv)
    assert spy.calls == [], "setup: held on the first pass"
    lenv.seed.event(MKT, now_of() - timedelta(minutes=1), "resumed", "owner signed in again")
    run_loop_once(lenv)
    assert [str(c["video_path"]) for c in spy.calls] == [str(path)], "the very next pass posts the clip"


def test_the_loop_posts_the_held_clip_once_the_stop_has_run_out(lenv, tmp_path, monkeypatch):
    from loopclock import active_clock

    path, _ = put_clip(lenv, tmp_path, "cr-1", "a")
    lstop(lenv, ago=timedelta(hours=1))  # ends 47 hours from now
    spy = install_post_spy(monkeypatch)
    run_loop_once(lenv)
    assert spy.calls == [], "setup: held now"
    clock = active_clock()
    assert clock is not None, "setup: the suite runs on the fixed midday clock"
    clock.advance(timedelta(hours=HOURS - 1, minutes=1))
    run_loop_once(lenv)
    assert [str(c["video_path"]) for c in spy.calls] == [str(path)]


def test_one_minute_before_the_end_of_the_stop_the_loop_still_posts_nothing(lenv, tmp_path, monkeypatch):
    from loopclock import active_clock

    put_clip(lenv, tmp_path, "cr-1", "a")
    lstop(lenv, ago=timedelta(hours=1))
    spy = install_post_spy(monkeypatch)
    active_clock().advance(timedelta(hours=HOURS - 1) - timedelta(minutes=1))
    run_loop_once(lenv)
    assert spy.calls == []


def test_without_a_stop_the_better_scored_contentrewards_clip_goes_first(lenv, tmp_path, monkeypatch):
    _allow_whop(monkeypatch)
    held, _ = put_clip(lenv, tmp_path, "cr-1", "a", score=95.0)
    put_clip(lenv, tmp_path, "wh-1", "a", source="whop", score=40.0)
    spy = install_post_spy(monkeypatch)
    run_loop_once(lenv)
    uploaded = [str(c["video_path"]) for c in spy.calls]
    assert uploaded and uploaded[0] == str(held), "control for the next test"


def test_the_loop_still_posts_a_clip_of_another_source_while_the_marketplace_is_stopped(lenv, tmp_path, monkeypatch):
    _allow_whop(monkeypatch)
    held, held_id = put_clip(lenv, tmp_path, "cr-1", "a", score=95.0)
    keep, _ = put_clip(lenv, tmp_path, "wh-1", "a", source="whop", score=40.0)
    lstop(lenv)
    spy = install_post_spy(monkeypatch)
    run_loop_once(lenv)
    uploaded = [str(c["video_path"]) for c in spy.calls]
    assert str(held) not in uploaded, "the contentrewards clip never reaches the poster"
    assert uploaded == [str(keep)], "the other source's clip is posted as before"
    assert lenv.rows("SELECT status FROM clips WHERE id=?", (held_id,)) == [("ready",)]


def test_a_stop_of_a_single_account_does_not_hold_the_marketplace_clips_of_the_other_account(lenv, tmp_path, monkeypatch):
    from loopkit import utcnow as now_of

    path, _ = put_clip(lenv, tmp_path, "cr-1", "a", platform="youtube")
    lenv.seed.event("ig1", now_of() - timedelta(hours=2), "challenge", "checkpoint")
    spy = install_post_spy(monkeypatch)
    run_loop_once(lenv)
    assert [(c["account_id"], str(c["video_path"])) for c in spy.calls] == [("yt1", str(path))]


# ================================================================================================================
# the length of a stop is cfg.block_hours, not a fixed 48 hours
# ================================================================================================================
MINUTE = timedelta(minutes=1)
SETTINGS = [6, 72]  # two non-default block_hours (the default is 48)


def with_hours(env, hours: float) -> None:
    use_settings(env, block_hours=hours)
    assert env.cfg.block_hours == hours, "setup: the setting took"


@pytest.mark.parametrize("hours", SETTINGS)
def test_scan_clips_holds_until_one_minute_before_the_configured_end_and_offers_from_one_minute_after(
        world, loop, hours):
    with_hours(world.env, hours)
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    until = stop_marketplace(world, ago=timedelta(hours=1)) + timedelta(hours=hours)
    before = clips_table(world)
    cands, stats = scan_at(world, loop, now=until - MINUTE, block_hours=hours)
    assert cands == [] and stats["ready"] == 0 and stats["marketplace_stopped"] == 1
    cands, stats = scan_at(world, loop, now=until + MINUTE, block_hours=hours)
    assert len(cands) == 1 and stats["ready"] == 1 and stats["marketplace_stopped"] == 0
    assert clips_table(world) == before, "the clips were never changed"


@pytest.mark.parametrize("hours", SETTINGS)
def test_no_clip_reason_names_the_hold_just_before_the_configured_end_and_not_just_after(world, loop, hours):
    with_hours(world.env, hours)
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    until = stop_marketplace(world, ago=timedelta(hours=1)) + timedelta(hours=hours)
    stats = scan_at(world, loop, now=until - MINUTE, block_hours=hours)[1]
    text = loop.no_clip_reason(acct(world), stats)
    assert text.startswith(HEAD) and "1 " + HELD_WORDS in text, text
    stats = scan_at(world, loop, now=until + MINUTE, block_hours=hours)[1]
    assert HELD_WORDS not in loop.no_clip_reason(acct(world), stats)


@pytest.mark.parametrize("hours", SETTINGS)
def test_post_plan_and_post_stage_hold_just_before_the_configured_end_and_plan_the_post_just_after(world, hours):
    with_hours(world.env, hours)
    cr(world, "cr-a")
    clip = world.clip("cr-a", "a")
    until = stop_marketplace(world, ago=timedelta(hours=1)) + timedelta(hours=hours)
    snap = world.snapshot()
    held_at = until - MINUTE
    e = plan_of(world.tick(now=held_at))["ig1"]
    res = world.stage("ig1", now=held_at)
    assert e["action"] == "skip" and HELD_WORDS in e["reason"] and e["reason"] == res["reason"]
    assert res["action"] == "skip"
    free_at = until + MINUTE
    e = plan_of(world.tick(now=free_at))["ig1"]
    res = world.stage("ig1", now=free_at)
    assert e["action"] == "would_post" and str(e["clip"]) == str(clip) == str(res["clip"])
    assert world.snapshot() == snap, "planning changed nothing"


@pytest.mark.parametrize("hours", SETTINGS)
def test_a_real_post_pass_holds_just_before_the_configured_end_and_posts_just_after(lenv, tmp_path, monkeypatch, hours):
    from loopclock import active_clock

    with_hours(lenv, hours)
    path, clip_id = put_clip(lenv, tmp_path, "cr-1", "a")
    lstop(lenv, ago=timedelta(hours=1))  # ends hours - 1 from now
    spy = install_post_spy(monkeypatch)
    clock = active_clock()
    assert clock is not None
    clock.advance(timedelta(hours=hours - 1) - MINUTE)
    before = lenv.rows("SELECT * FROM clips ORDER BY id")
    run_loop_once(lenv)
    assert spy.calls == [] and lenv.rows("SELECT * FROM posts") == []
    assert lenv.rows("SELECT * FROM clips ORDER BY id") == before, "held clips are unchanged"
    clock.advance(2 * MINUTE)
    run_loop_once(lenv)
    assert [str(c["video_path"]) for c in spy.calls] == [str(path)]


def test_configured_shorter_than_the_default_the_clips_are_offered_although_48_hours_would_still_hold(world, loop):
    with_hours(world.env, 6)
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    stop_marketplace(world, ago=timedelta(hours=10))
    cands, stats = scan_at(world, loop, block_hours=world.env.cfg.block_hours)
    assert len(cands) == 1 and stats["marketplace_stopped"] == 0
    assert world.stage("ig1")["action"] == "would_post"
    assert plan_of(world.tick())["ig1"]["action"] == "would_post"


def test_configured_longer_than_the_default_the_clips_are_still_held_although_48_hours_would_have_ended(world, loop):
    with_hours(world.env, 72)
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    stop_marketplace(world, ago=timedelta(hours=60))
    cands, stats = scan_at(world, loop, block_hours=world.env.cfg.block_hours)
    assert cands == [] and stats["marketplace_stopped"] == 1
    assert HELD_WORDS in world.stage("ig1")["reason"]
    assert HELD_WORDS in plan_of(world.tick())["ig1"]["reason"]


def test_a_real_post_pass_with_a_shorter_configured_stop_posts_although_48_hours_would_hold(lenv, tmp_path, monkeypatch):
    with_hours(lenv, 6)
    path, _ = put_clip(lenv, tmp_path, "cr-1", "a")
    lstop(lenv, ago=timedelta(hours=10))
    spy = install_post_spy(monkeypatch)
    run_loop_once(lenv)
    assert [str(c["video_path"]) for c in spy.calls] == [str(path)]


def test_a_real_post_pass_with_a_longer_configured_stop_holds_although_48_hours_would_have_ended(lenv, tmp_path,
                                                                                                monkeypatch):
    with_hours(lenv, 72)
    put_clip(lenv, tmp_path, "cr-1", "a")
    lstop(lenv, ago=timedelta(hours=60))
    spy = install_post_spy(monkeypatch)
    run_loop_once(lenv)
    assert spy.calls == []


@pytest.mark.parametrize("hours", SETTINGS)
def test_the_buffer_still_counts_held_clips_under_a_configured_stop_length(world, hours):
    with_hours(world.env, hours)
    use_settings(world.env, block_hours=hours, clip_buffer=2)
    cr(world, "cr-buf", platforms=["instagram"])
    world.clip("cr-buf", "a")
    world.clip("cr-buf", "b")
    stop_marketplace(world, ago=timedelta(hours=1))
    assert _clip_allowed(world, "cr-buf") is False


def test_a_direct_scan_with_block_hours_omitted_or_none_uses_48_hours(world, loop):
    cr(world, "cr-a")
    world.clip("cr-a", "a")
    at = stop_marketplace(world, ago=timedelta(hours=1))
    until = at + timedelta(hours=48)
    for extra in ({}, {"block_hours": None}, {"block_hours": 48}):
        cands, stats = scan_at(world, loop, now=until - MINUTE, **extra)
        assert cands == [] and stats["marketplace_stopped"] == 1, extra
        cands, stats = scan_at(world, loop, now=until + MINUTE, **extra)
        assert len(cands) == 1 and stats["marketplace_stopped"] == 0, extra
    # ten hours into the stop: a direct call that omits the argument still holds it, one told 6 hours does not
    ten = at + timedelta(hours=10)
    cands, stats = scan_at(world, loop, now=ten)
    assert cands == [] and stats["marketplace_stopped"] == 1
    cands, stats = scan_at(world, loop, now=ten, block_hours=6)
    assert len(cands) == 1 and stats["marketplace_stopped"] == 0
