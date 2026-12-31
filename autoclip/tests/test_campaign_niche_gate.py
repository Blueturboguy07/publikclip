"""Round 5: the loop works only on campaigns that fit an active account's niche and platform.

From a live run on the owner's PC the loop joined, fetched and clipped campaigns outside every
account's niche ("TestMu Conference 2026", "FX.CITY Trading Platform Clips", "Rivet Live", "Ult")
because they had the best score, and picked an Instagram and TikTok campaign for YouTube accounts.
Judged at the stage boundaries (what scout, fetch, clip and any join function are asked to do, and
what the fake browser is shown) and at post() (A36 to A39 in ASSUMPTIONS.md).
"""
from __future__ import annotations

import pytest

from loopkit import run_loop_once
from nichekit import (CAMPAIGNS, IN_KEYS, OUT_KEYS, cid, fleet, install_stages, pick, ready_clip,
                      youtube_only)

PASSES = 8
# Not progressed in any way: still waiting, or rejected by a gate. (A36)
PROGRESSED = {"picked", "joined", "fetched", "clipped", "ready", "posted", "submitted"}


def passes(env, n=PASSES):
    for _ in range(n):
        run_loop_once(env)


@pytest.fixture
def world(make_env, monkeypatch, public):
    public.result = False

    def build(accounts):
        env = make_env(accounts)
        return env, install_stages(monkeypatch)
    return build


@pytest.mark.parametrize("out_key", OUT_KEYS)
def test_a_campaign_outside_every_niche_is_never_joined_fetched_or_clipped(world, out_key):
    env, stages = world(fleet())
    pick(env, out_key, 99.0, cpm=9.0)          # the best score in the database, by far
    pick(env, "personal", 5.0)                 # a podcast campaign: in the music and podcasts niche
    passes(env)
    assert stages.touched(cid("personal")), "the control campaign in the music niche must be fetched"
    assert stages.touched(cid(out_key)) == [], (
        f"{CAMPAIGNS[out_key][0]!r} fits no account niche but was touched by {stages.touched(cid(out_key))}")


@pytest.mark.parametrize("in_key", IN_KEYS)
def test_a_campaign_in_a_niche_is_fetched_even_when_outside_campaigns_score_higher(world, in_key):
    env, stages = world(fleet())
    for key in OUT_KEYS:
        pick(env, key, 99.0, cpm=9.0)
    pick(env, in_key, 5.0)
    passes(env)
    assert stages.touched(cid(in_key)), f"{CAMPAIGNS[in_key][0]!r} fits an active niche and must be fetched"
    for key in OUT_KEYS:
        assert stages.touched(cid(key)) == []


@pytest.mark.parametrize("lanes, out_key, control_key", [
    (("gaming",), "jamieson", "play3"), (("gaming",), "personal", "tungle"),
    (("music",), "bingeplay", "ella"), (("music",), "tungle", "personal")])
def test_a_niche_with_no_active_account_does_not_count(world, lanes, out_key, control_key):
    env, stages = world(fleet(lanes))
    pick(env, out_key, 90.0, cpm=8.0)
    pick(env, control_key, 5.0)
    passes(env)
    assert stages.touched(cid(control_key))
    assert stages.touched(cid(out_key)) == [], "no running account has this niche"


@pytest.mark.parametrize("out_key", OUT_KEYS)
def test_a_new_out_of_niche_campaign_is_not_advanced_by_the_loop(world, out_key):
    env, stages = world(fleet())
    pick(env, out_key, 99.0, status="new", cpm=9.0)
    pick(env, "ella", 5.0, status="new")
    passes(env)
    status = env.rows("SELECT status FROM campaigns WHERE id=?", (cid(out_key),))[0][0]
    assert status not in PROGRESSED, f"out-of-niche campaign moved to {status!r}"
    assert stages.touched(cid(out_key)) == []


def test_a_campaign_without_a_platform_we_run_is_not_fetched_or_joined(world):
    env, stages = world(youtube_only())
    pick(env, "play3", 99.0, platforms=["instagram", "tiktok"])     # gaming, but no YouTube
    pick(env, "tungle", 5.0, platforms=["youtube"])
    passes(env)
    assert stages.touched(cid("tungle"))
    assert stages.touched(cid("play3")) == [], "Instagram and TikTok only: no YouTube account can use it"


def test_a_youtube_account_never_posts_for_an_instagram_and_tiktok_campaign(world, tmp_path, monkeypatch):
    """K5 (spec-rules.md, A2): a clip whose best platform is youtube inside a campaign that accepts only instagram and
    tiktok is never posted by a youtube account, and is now offered to the instagram account."""
    from autoclip import loop
    from fleetkit import run_passes
    from loopkit import utcnow

    env, stages = world(fleet())
    pick(env, "play3", 50.0, platforms=["instagram", "tiktok"])
    pick(env, "tungle", 50.0, platforms=["youtube"])
    wrong = ready_clip(env, tmp_path, "wrong-platform", cid("play3"), "youtube", 95)
    right = ready_clip(env, tmp_path, "ig", cid("play3"), "instagram", 60)
    control = ready_clip(env, tmp_path, "yt", cid("tungle"), "youtube", 55)
    wrong_id = int(env.rows("SELECT id FROM clips WHERE path=?", (str(wrong),))[0][0])
    # offered to the instagram account (it is the best scored clip there) and to no youtube account
    offered = loop.post_stage(env.conn, env.cfg, now=utcnow(), account_id="ig_gaming", dry_run=True)[0]
    assert offered["action"] == "would_post" and int(offered["clip"]) == wrong_id, offered
    for account in ("yt_gaming", "yt_music"):
        res = loop.post_stage(env.conn, env.cfg, now=utcnow(), account_id=account, dry_run=True)[0]
        assert not (res["action"] == "would_post" and int(res["clip"]) == wrong_id), (account, res)
    spy = run_passes(env, monkeypatch)
    posted = {(c["account_id"], str(c["video_path"])) for c in spy.calls}
    assert not any(a.startswith("yt_") and p == str(wrong) for a, p in posted), \
        "an Instagram and TikTok campaign went to a YouTube account"
    assert ("ig_gaming", str(right)) in posted or ("ig_gaming", str(wrong)) in posted, \
        "control: the Instagram account posts from that campaign"
    assert ("yt_gaming", str(control)) in posted, "control: the YouTube account posts its own campaign"
