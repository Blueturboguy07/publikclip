"""Posts with an unknown outcome across loop runs (SPEC section 4, ASSUMPTIONS.md A12, A17, A18).

* an `unknown` post is never uploaded again; later loop runs re-check it by reading the profile
  (a fake profile is swapped in at autoclip.post.recheck_unknown) and, when found, it becomes
  `published`;
* while unknown and younger than 24 h it blocks further posting on that account (judged through
  what the loop posts, so it does not matter whether pacing or the loop enforces it);
* once it has been looked for and not found for 24 h it stops blocking the account and is
  surfaced to the owner in the digest.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from conftest import make_campaign
from loopkit import (install_post_spy, install_recheck, loop_accounts, neutralize_stages, pick_campaign,
                     run_loop_once, seed_ready_clip, utcnow)

UNKNOWN_KEY = "key-unknown-1"


@pytest.fixture
def env(make_env, monkeypatch, public):
    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    pick_campaign(e, make_campaign(platforms=["instagram"], required_tags=["#acme"],
                                   required_mentions=["@acmepod"]))
    return e


def seed_unknown(env, tmp_path, hours_ago, *, name="unknown-clip.mp4"):
    video = tmp_path / name
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    seed_ready_clip(env, path=video)
    pid = env.seed.post(
        "ig1", utcnow() - timedelta(hours=hours_ago), key=UNKNOWN_KEY, status="unknown", post_url=None,
        post_id=None, verified_public=0, short_confirmed=0, video_path=str(video),
        error="upload clicked, no confirmation seen",
    )
    return pid, video


def status_of(env, pid):
    return env.rows("SELECT status, post_url FROM posts WHERE id=?", (pid,))[0]


def keys(env):
    return [r[0] for r in env.rows("SELECT idempotency_key FROM posts")]


# ---------------------------------------------------------------- found on a later run
def test_unknown_post_is_found_on_the_profile_and_becomes_published(env, tmp_path, monkeypatch, browser):
    pid, video = seed_unknown(env, tmp_path, hours_ago=2)
    spy = install_post_spy(monkeypatch, delegate_keys={UNKNOWN_KEY})
    profile = install_recheck(monkeypatch, found=True)

    run_loop_once(env)

    assert profile.calls, "the loop must re-check an unknown post by reading the profile"
    status, url = status_of(env, pid)
    assert status == "published" and url
    assert spy.uploads_of(video) == [], "an unknown post must never be uploaded again"
    assert browser.upload_calls == []
    assert keys(env).count(UNKNOWN_KEY) == 1


def test_unknown_post_not_found_yet_is_rechecked_again_on_the_next_run(env, tmp_path, monkeypatch, browser):
    pid, video = seed_unknown(env, tmp_path, hours_ago=2)
    spy = install_post_spy(monkeypatch, delegate_keys={UNKNOWN_KEY})
    profile = install_recheck(monkeypatch, found=False)

    run_loop_once(env)
    first = len(profile.calls)
    assert first >= 1
    assert status_of(env, pid)[0] == "unknown"

    profile.found = True  # the post shows up on the profile later
    run_loop_once(env)

    assert len(profile.calls) > first, "a later loop run must read the profile again"
    assert status_of(env, pid)[0] == "published"
    assert spy.uploads_of(video) == []
    assert browser.upload_calls == []


@pytest.mark.parametrize("found", [True, False])
def test_unknown_post_is_never_reuploaded_whatever_the_profile_says(env, tmp_path, monkeypatch, browser, found):
    pid, video = seed_unknown(env, tmp_path, hours_ago=5)
    spy = install_post_spy(monkeypatch, delegate_keys={UNKNOWN_KEY})
    install_recheck(monkeypatch, found=found)
    for _ in range(3):
        run_loop_once(env)
    assert spy.uploads_of(video) == []
    assert browser.upload_calls == []
    assert keys(env).count(UNKNOWN_KEY) == 1
    assert len(env.rows("SELECT id FROM posts WHERE clip_id=(SELECT clip_id FROM posts WHERE id=?)", (pid,))) == 1


# ---------------------------------------------------------------- blocking the account
def seed_next_clip(env, tmp_path, platform="instagram"):
    """Another ready clip. Instagram clips belong to cr-1; youtube ones to a youtube-only cr-2."""
    other = tmp_path / f"next-clip-{platform}.mp4"
    other.write_bytes(b"\x00" * 2048)
    campaign_id = "cr-1"
    if platform == "youtube":
        pick_campaign(env, make_campaign(id="cr-2", platforms=["youtube"], cpm_by_platform={"youtube": 3.0},
                                         required_tags=["#acme"], required_mentions=["@acmepod"]))
        campaign_id = "cr-2"
    seed_ready_clip(env, campaign_id=campaign_id, path=other, platform=platform)
    return other


@pytest.mark.parametrize("hours_ago", [1, 5, 23])
def test_loop_posts_nothing_new_on_an_account_with_a_recent_unknown_post(env, tmp_path, monkeypatch, hours_ago):
    seed_unknown(env, tmp_path, hours_ago=hours_ago)
    seed_next_clip(env, tmp_path)
    spy = install_post_spy(monkeypatch, delegate_keys={UNKNOWN_KEY})
    install_recheck(monkeypatch, found=False)
    run_loop_once(env)
    assert spy.calls == [], "ig1 is blocked by its unresolved unknown post, so nothing may go out on ig1"


def test_the_other_account_is_not_blocked_by_an_unknown_post(env, tmp_path, monkeypatch):
    seed_unknown(env, tmp_path, hours_ago=5)
    other = seed_next_clip(env, tmp_path, platform="youtube")
    spy = install_post_spy(monkeypatch, delegate_keys={UNKNOWN_KEY})
    install_recheck(monkeypatch, found=False)
    run_loop_once(env)
    assert [c["account_id"] for c in spy.uploads_of(other)] == ["yt1"]


# ---------------------------------------------------------------- not found after 24 h
def test_unknown_post_not_found_after_24h_stops_blocking_the_account(env, tmp_path, monkeypatch, browser):
    pid, video = seed_unknown(env, tmp_path, hours_ago=25)
    other = seed_next_clip(env, tmp_path)
    spy = install_post_spy(monkeypatch, delegate_keys={UNKNOWN_KEY})
    profile = install_recheck(monkeypatch, found=False)

    run_loop_once(env)

    assert profile.calls, "the profile must have been read before giving up"
    assert [c["account_id"] for c in spy.uploads_of(other)] == ["ig1"], \
        "the account is unblocked, so the next ready clip goes out on it"
    assert spy.uploads_of(video) == [], "giving up on an unknown post never means uploading it again"
    assert browser.upload_calls == []


def test_unknown_post_not_found_after_24h_with_the_real_profile_reader_under_the_fake_browser(
    env, tmp_path, monkeypatch, browser
):
    """Same 24 h rule with the real recheck_unknown: the tripwire browser shows an empty profile."""
    pid, video = seed_unknown(env, tmp_path, hours_ago=25)
    other = seed_next_clip(env, tmp_path)
    spy = install_post_spy(monkeypatch, delegate_keys={UNKNOWN_KEY})
    profile = install_recheck(monkeypatch, found=None)

    run_loop_once(env)

    assert profile.calls
    assert status_of(env, pid)[0] != "published", "nothing on the profile, so it cannot become published"
    assert spy.uploads_of(video) == [] and browser.upload_calls == []
    assert len(spy.uploads_of(other)) == 1


def test_unknown_post_not_found_after_24h_is_surfaced_to_the_owner_in_the_digest(env, tmp_path, monkeypatch):
    from autoclip import digest

    baseline = digest.build(env.conn, env.cfg)
    pid, video = seed_unknown(env, tmp_path, hours_ago=25)
    install_post_spy(monkeypatch, delegate_keys={UNKNOWN_KEY})
    install_recheck(monkeypatch, found=False)

    run_loop_once(env)
    text = digest.build(env.conn, env.cfg)

    assert chr(0x2014) not in text
    surfaced = (text.count("ig1") > baseline.count("ig1")
                or text.lower().count("unknown") > baseline.lower().count("unknown"))
    assert surfaced, "the owner must see the unknown post (account ig1) in the digest"


def test_a_found_post_is_not_reported_as_lost_in_the_digest(env, tmp_path, monkeypatch):
    from autoclip import digest

    seed_unknown(env, tmp_path, hours_ago=25)
    install_post_spy(monkeypatch, delegate_keys={UNKNOWN_KEY})
    install_recheck(monkeypatch, found=True)
    baseline = digest.build(env.conn, env.cfg)  # post still unknown here, so it may be flagged
    run_loop_once(env)
    text = digest.build(env.conn, env.cfg)
    assert text.lower().count("unknown") <= baseline.lower().count("unknown")
