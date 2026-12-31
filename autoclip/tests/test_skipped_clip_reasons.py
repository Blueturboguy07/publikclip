"""Say why a ready clip is not offered to an account, and stop stranding clips (spec-rules.md, Part A).

Written from the spec and the public contract only (autoclip.loop.scan_clips, loop.no_clip_reason, loop.post_stage,
loop.MAX_FAILS, autoclip.remote.tick). Nothing here reads the implementation.

What the spec fixes, and how each part is checked:
  A1. scan_clips returns four NEW counters next to the old ones: wrong_platform, other_platform, missing_file,
      attempts_used. Each counts ready clips of live, unblocked campaigns dropped for that reason for this account. A
      clip is counted under the FIRST reason in that order and never in `ready`. Every counter is checked with a case
      that is counted and a near identical case that is not.
  A2. A clip whose best_platform is a platform its campaign does not accept is offered to the platforms the campaign
      does accept (the stranded clip fix). Checked on scan_clips and on the real post stage.
  A3. no_clip_reason: the "clips ran out" text only when all four new counters are 0; otherwise "no ready clip for this
      account" plus a bracket list in the spec's wording and order; with ready above 0 the niche sentence stays and the
      list follows it. Missing keys count as 0.
  A4. The post plan of the remote status carries the same reason text.

Seams: the world of the remote visibility suite (a real fleet: ig1 and yt1 on podcasts, ig_g on gaming, ig_off
switched off; real database, real files). `loop.scan_clips(conn, acct, now, None, active_platforms, mark=False)` is the
call the loop itself makes to read the counters.

Assumptions where the spec is open (marked ASSUMPTION where used):
  * the bracket list may be written with round or square brackets; the test only needs the list to be introduced by
    one of "(" or "[" and to hold the pieces in the spec's order;
  * "live" means the campaign has not ended and is picked or joined (the world's campaigns end after the test clock).
"""
from __future__ import annotations

import os
import re
from datetime import timedelta

import pytest

from conftest import make_campaign
from loopkit import pick_campaign
from test_remote_visibility import NOW, plan_of, world  # noqa: F401  (world is a pytest fixture)

NEW_KEYS = ("wrong_platform", "other_platform", "missing_file", "attempts_used")
BOTH = ["instagram", "youtube"]
ACTIVE = {"instagram", "youtube"}
RAN_OUT = "no ready clips left, clips ran out"
HEAD = "no ready clip for this account"
BLOCKED_BRIEF = "Clip the best moments of the podcast episode. Official sound at 100% volume."


# ----------------------------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------------------------
@pytest.fixture
def loop():
    import importlib

    return importlib.import_module("autoclip.loop")


def acct(world, account_id: str = "ig1"):
    return next(a for a in world.env.cfg.accounts if a.id == account_id)


def scan(world, loop, account_id: str = "ig1", active=ACTIVE):
    cands, stats = loop.scan_clips(world.env.conn, acct(world, account_id), NOW, None, set(active), mark=False)
    return cands, stats


def new_counters(stats: dict) -> dict:
    return {k: stats.get(k) for k in NEW_KEYS}


def expect(**kw) -> dict:
    out = {k: 0 for k in NEW_KEYS}
    out.update(kw)
    return out


def camp(world, cid: str, platforms=None, status: str = "picked", **over):
    platforms = list(BOTH) if platforms is None else list(platforms)
    return world.podcast(cid, f"Podcast {cid}", status=status, platforms=platforms,
                         cpm_by_platform={p: 3.0 for p in platforms} or {"instagram": 3.0}, **over)


def path_of(world, clip_id: int) -> str:
    return world.env.rows("SELECT path FROM clips WHERE id=?", (clip_id,))[0][0]


def remove_file(world, clip_id: int) -> None:
    os.remove(path_of(world, clip_id))


def attempts(world, clip_id: int, account: str, n: int) -> None:
    from autoclip import db

    db.kv_set(world.env.conn, f"post_attempts:{clip_id}:{account}", n)


# ================================================================================================================
# setup sanity
# ================================================================================================================
def test_setup_a_plain_clip_is_ready_for_ig1_and_no_new_counter_moves(world, loop):
    camp(world, "cr-a")
    world.clip("cr-a", "a")
    cands, stats = scan(world, loop)
    assert len(cands) == 1, "control: the clip is on offer"
    assert stats["ready"] == 1
    assert new_counters(stats) == expect(), "every new counter exists and is 0 for a clean clip"


def test_the_new_counters_are_integers_and_exist_even_when_there_is_nothing(world, loop):
    _c, stats = scan(world, loop)
    for key in NEW_KEYS:
        assert key in stats and isinstance(stats[key], int) and not isinstance(stats[key], bool), (key, stats)
    assert new_counters(stats) == expect()
    assert loop.MAX_FAILS == 3, "the spec's wording shows 'tried 3 times here' for the default"


# ================================================================================================================
# A1: wrong_platform
# ================================================================================================================
def test_a_clip_of_a_campaign_that_does_not_list_the_accounts_platform_counts_as_wrong_platform(world, loop):
    camp(world, "cr-yt", platforms=["youtube"])
    world.clip("cr-yt", "a", platform="youtube")
    cands, stats = scan(world, loop, "ig1")
    assert cands == [] and stats["ready"] == 0
    assert new_counters(stats) == expect(wrong_platform=1)
    # the near twin: the account that IS on the listed platform keeps the clip
    cands, stats = scan(world, loop, "yt1")
    assert len(cands) == 1 and stats["ready"] == 1 and new_counters(stats) == expect()


def test_a_campaign_listing_the_accounts_platform_among_others_is_not_wrong_platform(world, loop):
    camp(world, "cr-both", platforms=BOTH)
    world.clip("cr-both", "a", platform="instagram")
    _c, stats = scan(world, loop, "ig1")
    assert stats["ready"] == 1 and new_counters(stats) == expect()


def test_a_campaign_listing_no_platform_is_not_wrong_platform_for_anyone(world, loop):
    """K4: a campaign that lists no platforms accepts every platform, so wrong_platform is never counted for it."""
    c = camp(world, "cr-any", platforms=[])
    assert list(c.platforms) == [], "setup: the campaign lists no platform"
    world.clip("cr-any", "a", platform="instagram")
    for account in ("ig1", "yt1"):
        _c, stats = scan(world, loop, account)
        assert stats["wrong_platform"] == 0, (account, stats)
    _c, stats = scan(world, loop, "ig1")
    assert stats["ready"] == 1 and new_counters(stats) == expect(), "the clip's own platform keeps it"


def test_k4_a_clip_best_on_instagram_in_an_unrestricted_campaign_is_other_platform_for_a_youtube_account(world, loop):
    camp(world, "cr-any", platforms=[])
    world.clip("cr-any", "a", platform="instagram")
    cands, stats = scan(world, loop, "yt1")
    assert cands == [] and stats["ready"] == 0
    assert new_counters(stats) == expect(other_platform=1), "left for the active instagram account"
    # near twin: no active instagram account covers it, so youtube may take it
    cands, stats = scan(world, loop, "yt1", active={"youtube"})
    assert len(cands) == 1 and stats["ready"] == 1 and new_counters(stats) == expect()
    # and the instagram account itself keeps the clip
    _c, stats = scan(world, loop, "ig1")
    assert stats["ready"] == 1 and new_counters(stats) == expect()


def test_wrong_platform_counts_every_clip_not_just_one(world, loop):
    camp(world, "cr-yt", platforms=["youtube"])
    for name in "abc":
        world.clip("cr-yt", name, platform="youtube")
    camp(world, "cr-ig", platforms=["instagram"])
    world.clip("cr-ig", "a", platform="instagram")
    _c, stats = scan(world, loop, "ig1")
    assert new_counters(stats) == expect(wrong_platform=3)
    assert stats["ready"] == 1


# ================================================================================================================
# A1 and A2: other_platform and the stranded clip fix
# ================================================================================================================
def test_a_clip_best_for_another_active_platform_is_left_for_it_and_counted(world, loop):
    camp(world, "cr-both", platforms=BOTH)
    world.clip("cr-both", "a", platform="youtube")
    cands, stats = scan(world, loop, "ig1")
    assert cands == [] and stats["ready"] == 0
    assert new_counters(stats) == expect(other_platform=1)
    cands, stats = scan(world, loop, "yt1")
    assert len(cands) == 1 and stats["ready"] == 1 and new_counters(stats) == expect(), "yt1 gets the clip"


def test_a_clip_best_for_the_accounts_own_platform_is_not_other_platform(world, loop):
    camp(world, "cr-both", platforms=BOTH)
    world.clip("cr-both", "a", platform="instagram")
    _c, stats = scan(world, loop, "ig1")
    assert stats["ready"] == 1 and new_counters(stats) == expect()
    _c, stats = scan(world, loop, "yt1")
    assert new_counters(stats) == expect(other_platform=1), "and yt1 leaves it to instagram"


def test_other_platform_needs_an_active_account_on_that_platform(world, loop):
    camp(world, "cr-both", platforms=BOTH)
    world.clip("cr-both", "a", platform="youtube")
    _c, stats = scan(world, loop, "ig1", active={"instagram", "youtube"})
    assert new_counters(stats) == expect(other_platform=1), "control: youtube is covered"
    cands, stats = scan(world, loop, "ig1", active={"instagram"})
    assert len(cands) == 1 and stats["ready"] == 1 and new_counters(stats) == expect(), \
        "no active youtube account covers it, so instagram may take it"


def test_the_rule_applies_to_a_campaign_that_lists_no_platforms(world, loop):
    camp(world, "cr-any", platforms=[])
    world.clip("cr-any", "a", platform="youtube")
    _c, stats = scan(world, loop, "ig1")
    assert new_counters(stats) == expect(other_platform=1), "an unrestricted campaign accepts youtube, so it is kept"


def test_a2_a_clip_best_for_a_platform_its_campaign_does_not_accept_is_offered_to_the_accepted_one(world, loop):
    camp(world, "cr-ig-only", platforms=["instagram"])
    world.clip("cr-ig-only", "a", platform="youtube")  # best_platform youtube, but the campaign wants instagram only
    cands, stats = scan(world, loop, "ig1")
    assert len(cands) == 1 and stats["ready"] == 1, "stranded no more: instagram accepts it"
    assert new_counters(stats) == expect()
    _c, stats = scan(world, loop, "yt1")
    assert new_counters(stats) == expect(wrong_platform=1), "and youtube is not accepted at all"


def test_a2_the_same_holds_the_other_way_round(world, loop):
    camp(world, "cr-yt-only", platforms=["youtube"])
    world.clip("cr-yt-only", "a", platform="instagram")
    cands, stats = scan(world, loop, "yt1")
    assert len(cands) == 1 and stats["ready"] == 1 and new_counters(stats) == expect()
    _c, stats = scan(world, loop, "ig1")
    assert new_counters(stats) == expect(wrong_platform=1)


def test_a2_on_the_real_post_stage_the_stranded_clip_is_posted_but_a_normal_one_is_still_left(world):
    camp(world, "cr-ig-only", platforms=["instagram"])
    stranded = world.clip("cr-ig-only", "a", platform="youtube")
    res = world.stage("ig1")
    assert res["action"] == "would_post" and int(res["clip"]) == stranded, res
    # control: the same clip in a campaign that accepts both stays with youtube
    world.env.conn.execute("UPDATE clips SET status='excluded' WHERE id=?", (stranded,))
    world.env.conn.commit()
    camp(world, "cr-both", platforms=BOTH)
    keep = world.clip("cr-both", "b", platform="youtube")
    assert world.stage("ig1")["action"] == "skip", "left for its best platform"
    assert world.stage("yt1")["action"] == "would_post" and int(world.stage("yt1")["clip"]) == keep


# ================================================================================================================
# A1: missing_file
# ================================================================================================================
def test_a_clip_whose_file_is_gone_counts_as_missing_file(world, loop):
    camp(world, "cr-a")
    cid = world.clip("cr-a", "a")
    _c, stats = scan(world, loop)
    assert stats["ready"] == 1, "control: with the file the clip is ready"
    remove_file(world, cid)
    cands, stats = scan(world, loop)
    assert cands == [] and stats["ready"] == 0
    assert new_counters(stats) == expect(missing_file=1)


def test_missing_file_counts_each_missing_clip_and_only_those(world, loop):
    camp(world, "cr-a")
    ids = [world.clip("cr-a", n) for n in "abcd"]
    remove_file(world, ids[0])
    remove_file(world, ids[2])
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect(missing_file=2) and stats["ready"] == 2


# ================================================================================================================
# A1: attempts_used
# ================================================================================================================
def test_a_clip_the_account_already_tried_max_fails_times_counts_as_attempts_used(world, loop):
    camp(world, "cr-a")
    cid = world.clip("cr-a", "a")
    attempts(world, cid, "ig1", loop.MAX_FAILS - 1)
    _c, stats = scan(world, loop)
    assert stats["ready"] == 1 and new_counters(stats) == expect(), "one attempt short of the limit is still on offer"
    attempts(world, cid, "ig1", loop.MAX_FAILS)
    cands, stats = scan(world, loop)
    assert cands == [] and stats["ready"] == 0 and new_counters(stats) == expect(attempts_used=1)
    attempts(world, cid, "ig1", loop.MAX_FAILS + 4)
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect(attempts_used=1), "above the limit counts too"


def test_attempts_of_another_account_or_another_clip_do_not_count(world, loop):
    camp(world, "cr-a")
    mine = world.clip("cr-a", "a")
    other = world.clip("cr-a", "b")
    attempts(world, mine, "yt1", loop.MAX_FAILS)       # another account used up its attempts on my clip
    attempts(world, other, "ig_g", loop.MAX_FAILS)     # and another account on the other clip
    _c, stats = scan(world, loop, "ig1")
    assert stats["ready"] == 2 and new_counters(stats) == expect()
    attempts(world, other, "ig1", loop.MAX_FAILS)
    _c, stats = scan(world, loop, "ig1")
    assert stats["ready"] == 1 and new_counters(stats) == expect(attempts_used=1)


def test_the_attempt_limit_follows_loop_max_fails(world, loop, monkeypatch):
    camp(world, "cr-a")
    cid = world.clip("cr-a", "a")
    attempts(world, cid, "ig1", 4)
    monkeypatch.setattr(loop, "MAX_FAILS", 5)
    _c, stats = scan(world, loop)
    assert stats["ready"] == 1 and new_counters(stats) == expect(), "4 tries are below a limit of 5"
    monkeypatch.setattr(loop, "MAX_FAILS", 4)
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect(attempts_used=1), "and at the limit of 4 the clip is used up"


# ================================================================================================================
# A1: precedence, one reason per clip, in the order wrong_platform, other_platform, missing_file, attempts_used
# ================================================================================================================
def _clip_with_everything_wrong(world, loop):
    """A clip of a youtube-only campaign (wrong for ig1), best on youtube (other platform), file gone, attempts used."""
    camp(world, "cr-yt", platforms=["youtube"])
    cid = world.clip("cr-yt", "a", platform="youtube")
    remove_file(world, cid)
    attempts(world, cid, "ig1", loop.MAX_FAILS)
    return cid


def test_wrong_platform_wins_over_every_later_reason(world, loop):
    _clip_with_everything_wrong(world, loop)
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect(wrong_platform=1) and stats["ready"] == 0


def test_other_platform_wins_over_missing_file_and_attempts_used(world, loop):
    camp(world, "cr-both", platforms=BOTH)
    cid = world.clip("cr-both", "a", platform="youtube")
    remove_file(world, cid)
    attempts(world, cid, "ig1", loop.MAX_FAILS)
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect(other_platform=1)


def test_other_platform_wins_over_attempts_used(world, loop):
    camp(world, "cr-both", platforms=BOTH)
    cid = world.clip("cr-both", "a", platform="youtube")
    attempts(world, cid, "ig1", loop.MAX_FAILS)
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect(other_platform=1)


def test_missing_file_wins_over_attempts_used(world, loop):
    camp(world, "cr-a")
    cid = world.clip("cr-a", "a")
    remove_file(world, cid)
    attempts(world, cid, "ig1", loop.MAX_FAILS)
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect(missing_file=1)


def test_wrong_platform_wins_over_missing_file_alone(world, loop):
    camp(world, "cr-yt", platforms=["youtube"])
    cid = world.clip("cr-yt", "a", platform="instagram")  # best instagram: the stranded fix keeps other_platform out
    remove_file(world, cid)
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect(wrong_platform=1)


def test_each_clip_is_counted_exactly_once_across_a_mixed_shelf(world, loop):
    camp(world, "cr-yt", platforms=["youtube"])
    world.clip("cr-yt", "w1", platform="youtube")                                   # wrong_platform
    world.clip("cr-yt", "w2", platform="youtube")                                   # wrong_platform
    camp(world, "cr-both", platforms=BOTH)
    world.clip("cr-both", "o1", platform="youtube")                                 # other_platform
    m = world.clip("cr-both", "m1", platform="instagram")                           # missing_file
    remove_file(world, m)
    t = world.clip("cr-both", "t1", platform="instagram")                           # attempts_used
    attempts(world, t, "ig1", loop.MAX_FAILS)
    world.clip("cr-both", "ok1", platform="instagram")                              # ready
    world.clip("cr-both", "ok2", platform="instagram")                              # ready
    cands, stats = scan(world, loop)
    assert new_counters(stats) == expect(wrong_platform=2, other_platform=1, missing_file=1, attempts_used=1)
    assert stats["ready"] == 2 and len(cands) == 2


def test_scanning_changes_nothing_when_not_marking(world, loop):
    camp(world, "cr-yt", platforms=["youtube"])
    world.clip("cr-yt", "a", platform="youtube")
    before = world.snapshot()
    scan(world, loop)
    scan(world, loop)
    assert world.snapshot() == before


# ================================================================================================================
# A1: only live, unblocked campaigns
# ================================================================================================================
def test_a_blocked_campaigns_clips_do_not_move_the_new_counters(world, loop):
    camp(world, "cr-ok", platforms=["youtube"])
    world.clip("cr-ok", "a", platform="youtube")
    camp(world, "cr-blocked", platforms=["youtube"], brief=BLOCKED_BRIEF)
    world.clip("cr-blocked", "a", platform="youtube")
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect(wrong_platform=1), "only the unblocked campaign's clip is counted"
    # the same fixture without the block counts both: the block is what keeps it out
    world.env.conn.execute("UPDATE campaigns SET json=json_set(json, '$.brief_text', ?) WHERE id=?",
                           ("Clip the best moments of the podcast episode and add captions.", "cr-blocked"))
    world.env.conn.commit()
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect(wrong_platform=2), "control: unblocked, both are counted"


def test_a_blocked_campaigns_missing_file_is_not_counted(world, loop):
    camp(world, "cr-blocked", brief=BLOCKED_BRIEF)
    cid = world.clip("cr-blocked", "a")
    remove_file(world, cid)
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect() and stats["ready"] == 0


def test_an_ended_campaign_is_not_live_and_its_clips_are_not_counted(world, loop):
    # ASSUMPTION: "live" includes "has not ended"
    camp(world, "cr-live", platforms=["youtube"])
    world.clip("cr-live", "a", platform="youtube")
    camp(world, "cr-over", platforms=["youtube"], ends_at=(NOW - timedelta(days=3)).isoformat())
    world.clip("cr-over", "a", platform="youtube")
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect(wrong_platform=1), "only the live campaign's clip"


def test_clips_that_are_not_ready_are_not_counted(world, loop):
    camp(world, "cr-yt", platforms=["youtube"])
    cid = world.clip("cr-yt", "a", platform="youtube")
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect(wrong_platform=1), "control: ready clip counted"
    world.env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (cid,))
    world.env.conn.commit()
    _c, stats = scan(world, loop)
    assert new_counters(stats) == expect(), "a clip that is no longer ready is nobody's reason"


# ================================================================================================================
# A3: the reason text
# ================================================================================================================
def stats_of(**kw) -> dict:
    base = {"ready": 0, "other_niche": 0, "no_layer": 0, "duplicate": 0}
    base.update(kw)
    return base


def test_with_nothing_dropped_the_clips_ran_out_text_is_unchanged(world, loop):
    text = loop.no_clip_reason(acct(world), stats_of())
    assert text.startswith(RAN_OUT), text
    for key in NEW_KEYS:
        text = loop.no_clip_reason(acct(world), stats_of(**{key: 1}))
        assert not text.startswith(RAN_OUT), f"{key} is a reason, so this is not 'ran out': {text}"
        assert text.startswith(HEAD), (key, text)


def test_older_callers_without_the_new_keys_still_get_the_old_text(world, loop):
    old = {"ready": 0, "other_niche": 0, "no_layer": 0, "duplicate": 0}
    assert loop.no_clip_reason(acct(world), old).startswith(RAN_OUT)
    assert loop.no_clip_reason(acct(world), stats_of(ready=2, other_niche=3)) == \
        loop.no_clip_reason(acct(world), stats_of(ready=2, other_niche=3, **expect()))


@pytest.mark.parametrize("key, count, piece", [
    ("wrong_platform", 4, "4 for another platform only"),
    ("other_platform", 5, "5 kept for another platform"),
    ("missing_file", 6, "6 with a missing file"),
    ("attempts_used", 7, "7 already tried 3 times here"),
])
def test_each_new_reason_has_its_exact_wording(world, loop, key, count, piece):
    text = loop.no_clip_reason(acct(world), stats_of(**{key: count}))
    assert text.startswith(HEAD), text
    assert piece in text, text
    for other_piece in ("for another platform only", "kept for another platform", "with a missing file",
                        "already tried"):
        if other_piece not in piece:
            assert other_piece not in text, f"only the non-zero reason is listed: {text}"
    # a zero counter is not listed
    assert "0 " + piece.split(" ", 1)[1] not in text


def test_the_reason_list_is_in_brackets_in_the_specs_order(world, loop):
    text = loop.no_clip_reason(acct(world), stats_of(wrong_platform=5, other_platform=6, missing_file=7,
                                                    attempts_used=8, no_layer=11, duplicate=12))
    assert text.startswith(HEAD), text
    pieces = ["5 for another platform only", "6 kept for another platform", "7 with a missing file",
              "8 already tried 3 times here"]
    positions = [text.find(p) for p in pieces]
    assert all(p >= 0 for p in positions), text
    assert positions == sorted(positions), f"wrong order: {text}"
    nl = re.search(r"\b11\b", text)
    dup = re.search(r"\b12\b", text)
    assert nl and dup, f"the existing no_layer and duplicate counts are listed too: {text}"
    assert positions[-1] < nl.start() < dup.start(), f"no_layer and duplicate come after the new reasons: {text}"
    # ASSUMPTION: the list sits inside round or square brackets
    opener = max(text.rfind("(", 0, positions[0] + 1), text.rfind("[", 0, positions[0] + 1))
    assert opener >= 0, f"the list opens with a bracket before the first reason: {text}"
    closer = min([i for i in (text.find(")", dup.end()), text.find("]", dup.end())) if i >= 0] or [-1])
    assert closer >= 0, f"and closes after the last one: {text}"


def test_a_subset_keeps_the_order_and_lists_only_what_is_non_zero(world, loop):
    text = loop.no_clip_reason(acct(world), stats_of(attempts_used=2, wrong_platform=3))
    a, b = text.find("3 for another platform only"), text.find("2 already tried 3 times here")
    assert 0 <= a < b, text
    assert "kept for another platform" not in text and "missing file" not in text


def test_the_attempt_number_shown_is_loop_max_fails(world, loop, monkeypatch):
    monkeypatch.setattr(loop, "MAX_FAILS", 5)
    text = loop.no_clip_reason(acct(world), stats_of(attempts_used=8))
    assert "8 already tried 5 times here" in text, text
    assert "tried 3 times" not in text


def test_with_a_ready_clip_the_niche_sentence_stays_and_the_new_reasons_follow_it(world, loop):
    base = loop.no_clip_reason(acct(world), stats_of(ready=3, other_niche=7))
    assert "niche" in base, f"setup: the old text is the niche sentence: {base}"
    assert not base.startswith(HEAD) and not base.startswith(RAN_OUT)
    both = loop.no_clip_reason(acct(world), stats_of(ready=3, other_niche=7, wrong_platform=2, missing_file=1))
    assert both.startswith(base.rstrip()), f"the niche sentence comes first, unchanged:\n{base}\n{both}"
    assert len(both) > len(base)
    assert not both.startswith(HEAD)
    assert both.find("2 for another platform only") > len(base) - 1
    assert both.find("1 with a missing file") > both.find("2 for another platform only")
    assert "kept for another platform" not in both and "already tried" not in both


def test_with_a_ready_clip_and_no_new_counter_the_text_is_exactly_as_today(world, loop):
    a = loop.no_clip_reason(acct(world), stats_of(ready=3, other_niche=7))
    b = loop.no_clip_reason(acct(world), stats_of(ready=3, other_niche=7, wrong_platform=0, other_platform=0,
                                                 missing_file=0, attempts_used=0))
    assert a == b


def test_the_text_never_holds_an_em_dash(world, loop):
    text = loop.no_clip_reason(acct(world), stats_of(wrong_platform=1, other_platform=1, missing_file=1,
                                                    attempts_used=1, no_layer=1, duplicate=1))
    assert chr(0x2014) not in text


# ================================================================================================================
# A3 and A4 end to end: the real post stage and the remote post plan say the same thing
# ================================================================================================================
def test_the_real_post_stage_and_the_post_plan_name_the_wrong_platform(world):
    camp(world, "cr-yt", platforms=["youtube"])
    world.clip("cr-yt", "a", platform="youtube")
    res = world.stage("ig1")
    assert res["action"] == "skip" and "no eligible clip" in res["reason"], res
    assert HEAD in res["reason"] and "1 for another platform only" in res["reason"], res["reason"]
    assert RAN_OUT not in res["reason"]
    plan = plan_of(world.tick())
    assert plan["ig1"]["action"] == "skip" and plan["ig1"]["reason"] == res["reason"]
    assert plan["yt1"]["action"] == "would_post", "control: the youtube account is not held back"


def test_the_plan_names_a_clip_kept_for_another_platform(world):
    camp(world, "cr-both", platforms=BOTH)
    world.clip("cr-both", "a", platform="youtube")
    res = world.stage("ig1")
    assert res["action"] == "skip" and "1 kept for another platform" in res["reason"], res
    plan = plan_of(world.tick())
    assert plan["ig1"]["reason"] == res["reason"]
    assert plan["yt1"]["action"] == "would_post"


def test_the_plan_names_a_missing_file(world):
    camp(world, "cr-a")
    cid = world.clip("cr-a", "a")
    assert world.stage("ig1")["action"] == "would_post", "control: with the file the clip is offered"
    remove_file(world, cid)
    res = world.stage("ig1")
    assert res["action"] == "skip" and "1 with a missing file" in res["reason"], res
    assert plan_of(world.tick())["ig1"]["reason"] == res["reason"]


def test_the_plan_names_a_clip_already_tried_three_times(world):
    camp(world, "cr-a")
    cid = world.clip("cr-a", "a")
    attempts(world, cid, "ig1", 3)
    res = world.stage("ig1")
    assert res["action"] == "skip" and "1 already tried 3 times here" in res["reason"], res
    assert plan_of(world.tick())["ig1"]["reason"] == res["reason"]


def test_no_clips_at_all_still_says_clips_ran_out(world):
    camp(world, "cr-a")
    res = world.stage("ig1")
    assert res["action"] == "skip" and RAN_OUT in res["reason"], res


def test_the_post_plan_reason_does_not_change_the_database(world):
    camp(world, "cr-yt", platforms=["youtube"])
    cid = world.clip("cr-yt", "a", platform="youtube")
    remove_file(world, cid)
    before = world.snapshot()
    world.tick()
    assert world.snapshot() == before
