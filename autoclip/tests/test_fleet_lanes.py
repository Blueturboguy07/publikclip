"""The real planned fleet: 2 Instagram and 2 YouTube accounts created the same day, one niche each.

The older suites use one account per platform, which hid bugs that only show with a second account on
a platform: clip choice counted per platform, niche lanes, and hashtags from the wrong niche.
Judged through what the loop hands to post() (A15, A17, A29 to A33 in ASSUMPTIONS.md).
"""
from __future__ import annotations

import re

import pytest

from fleetkit import (HOOK_WORDS, LANES, NEUTRAL_HOOK, ONE, PAIRS, TWO, first_by_account, foreign,
                      pick_fleet, post_at, prior_posts, ready, fleet_accounts, run_passes)
from loopkit import neutralize_stages, utcnow
from datetime import timedelta

BANNED = {"fyp", "reels", "explore"}


@pytest.fixture
def fleet(make_env, monkeypatch, public):
    public.result = False
    env = make_env(fleet_accounts())
    neutralize_stages(monkeypatch)
    pick_fleet(env)
    return env


def tags_of(call) -> set[str]:
    inline = set(re.findall(r"#(\w+)", str(call["caption"]).lower()))
    return {str(t).lstrip("#").lower() for t in call["hashtags"]} | inline


def topical(call) -> set[str]:
    """The tags that are neither required by the campaign nor the paid label. DL1 puts exactly one #ad on every paid
    clip that names no other label, so it must be there and it is not a topical tag."""
    tags = tags_of(call)
    assert "ad" in tags, f"a paid clip must carry #ad: {sorted(tags)}"
    return tags - {"acme", "ad"}


def post_one(fleet, tmp_path, monkeypatch, account, candidates):
    ready(fleet, tmp_path, "only", account, 80, TWO, tags=candidates)
    spy = run_passes(fleet, monkeypatch, minutes=120)
    calls = [c for c in spy.calls if c["account_id"] == account]
    assert calls, f"{account} must post its one ready clip (spy saw {[c['account_id'] for c in spy.calls]})"
    return calls[0]


# ------------------------------------------------ 1. first 5 posts PER ACCOUNT pick the most original
@pytest.mark.parametrize("platform, prior_a, prior_b", [
    ("instagram", 5, 0), ("instagram", 5, 4), ("instagram", 9, 2), ("youtube", 5, 0)])
def test_second_account_on_a_platform_is_originality_first_after_the_first_made_five_posts(
        fleet, tmp_path, monkeypatch, platform, prior_a, prior_b):
    a, b = PAIRS[platform]
    prior_posts(fleet, tmp_path, a, prior_a)
    prior_posts(fleet, tmp_path, b, prior_b)
    a_plain = ready(fleet, tmp_path, "plain", a, 95, ONE)
    ready(fleet, tmp_path, "original", a, 60, TWO)
    ready(fleet, tmp_path, "mid", b, 75, ONE)
    ready(fleet, tmp_path, "plain", b, 95, ONE)
    b_original = ready(fleet, tmp_path, "original", b, 60, TWO)
    first = first_by_account(run_passes(fleet, monkeypatch))
    assert first.get(b) == str(b_original), (
        f"{b} has {prior_b} posts of its own: its next pick must be the most original clip, "
        f"even though {a} already made {prior_a} posts on the same platform")
    assert first.get(a) == str(a_plain), f"{a} is past its first five posts: it picks by score"


# ------------------------------------------------ 2. originality evidence and perceptual hash gates
@pytest.mark.parametrize("account, prior", [("ig_b", 6), ("yt_b", 6), ("ig_b", 0)])
def test_a_clip_with_no_information_adding_layer_is_skipped_for_another_clip(
        fleet, tmp_path, monkeypatch, account, prior):
    prior_posts(fleet, tmp_path, account, prior)
    bare = ready(fleet, tmp_path, "bare", account, 99, [])
    good = ready(fleet, tmp_path, "good", account, 60, ONE)
    spy = run_passes(fleet, monkeypatch)
    assert spy.uploads_of(bare) == [], "a clip whose evidence has no information-adding layer must never post"
    assert [c for c in spy.calls if str(c["video_path"]) == str(good)], "the clip with a layer must post"


@pytest.mark.parametrize("account, prior", [("ig_b", 0), ("yt_b", 6)])
def test_when_only_clips_without_a_layer_exist_nothing_is_posted(fleet, tmp_path, monkeypatch, account, prior):
    prior_posts(fleet, tmp_path, account, prior)
    ready(fleet, tmp_path, "bare-1", account, 90, [])
    ready(fleet, tmp_path, "bare-2", account, 85, [])
    spy = run_passes(fleet, monkeypatch)
    assert spy.calls == [], f"nothing with a layer to post, yet the loop posted {len(spy.calls)}"


@pytest.mark.parametrize("owner, poster", [("ig_a", "ig_a"), ("ig_a", "ig_b")])
def test_a_clip_matching_an_already_posted_clip_on_the_platform_is_never_posted(
        fleet, tmp_path, monkeypatch, owner, poster):
    """Same account, and a different account on the same platform."""
    old = ready(fleet, tmp_path, "old", owner, 70, ONE, phash="ph-dup")
    post_at(fleet, owner, utcnow() - timedelta(days=2), old, "k-dup-old")
    dup = ready(fleet, tmp_path, "dup", poster, 99, ONE, phash="ph-dup")
    alt = ready(fleet, tmp_path, "alt", poster, 60, ONE)
    spy = run_passes(fleet, monkeypatch)
    assert spy.uploads_of(dup) == [], "same perceptual hash as a posted clip on this platform: never post it"
    assert [c for c in spy.calls if str(c["video_path"]) == str(alt)], "the unrelated clip still posts"


# ------------------------------------------------ 3. niche lanes
@pytest.mark.parametrize("platform", ["instagram", "youtube"])
def test_each_account_posts_only_clips_from_campaigns_of_its_niche(fleet, tmp_path, monkeypatch, platform):
    a, b = PAIRS[platform]
    lane_paths = {a: {str(ready(fleet, tmp_path, f"x{i}", a, s, TWO)) for i, s in enumerate((95, 90))},
                  b: {str(ready(fleet, tmp_path, f"x{i}", b, s, TWO)) for i, s in enumerate((60, 55))}}
    spy = run_passes(fleet, monkeypatch)
    assert {c["account_id"] for c in spy.calls} == {a, b}, "both accounts have clips in their lane and must post"
    for c in spy.calls:
        assert str(c["video_path"]) in lane_paths[c["account_id"]], (
            f"{c['account_id']} ({LANES[c['account_id']]['niche']}) posted a clip from another niche's campaign")


def test_a_gaming_clip_is_not_posted_by_the_music_account_while_a_music_clip_exists(
        fleet, tmp_path, monkeypatch):
    busy = ready(fleet, tmp_path, "busy", "yt_a", 50, ONE)
    post_at(fleet, "yt_a", utcnow() - timedelta(hours=1), busy, "k-yt-a-busy")  # the gaming account must rest
    gaming = ready(fleet, tmp_path, "gaming", "yt_a", 95, TWO)
    music = ready(fleet, tmp_path, "music", "yt_b", 70, TWO)
    spy = run_passes(fleet, monkeypatch, minutes=80)
    assert spy.uploads_of(gaming) == [], "the gaming clip must wait for a gaming account, not go to the music one"
    assert first_by_account(spy).get("yt_b") == str(music)


@pytest.mark.parametrize("account", list(LANES))
def test_topical_hashtags_fit_the_niche_of_the_account(fleet, tmp_path, monkeypatch, account):
    own = [f"#{t}" for t in LANES[account]["vocab"][:3]]
    other = [f"#{t}" for t in foreign(account)[:5]]
    call = post_one(fleet, tmp_path, monkeypatch, account, own + other)
    tags = topical(call)
    assert not (tags & set(foreign(account))), f"{account} got tags from another niche: {sorted(tags)}"
    assert len(tags & set(LANES[account]["vocab"])) >= 3
    assert 3 <= len(tags) <= 5 and not (tags & BANNED)


# ------------------------------------------------ 4. no filler hashtags
@pytest.mark.parametrize("account", list(LANES))
def test_few_campaign_tags_still_give_three_to_five_niche_tags_never_hook_words(
        fleet, tmp_path, monkeypatch, account):
    call = post_one(fleet, tmp_path, monkeypatch, account, [f"#{LANES[account]['vocab'][0]}"])
    tags = topical(call)
    assert 3 <= len(tags) <= 5, f"{account}: topical tags {sorted(tags)}"
    assert not (tags & HOOK_WORDS), f"hashtags built from hook words: {sorted(tags & HOOK_WORDS)}"
    assert not (tags & set(foreign(account))) and not (tags & BANNED)
    assert len(tags & set(LANES[account]["vocab"])) >= 2, f"tags are not about the niche: {sorted(tags)}"
    assert NEUTRAL_HOOK.split()[0].lower() in str(call["caption"]).lower()


@pytest.mark.parametrize("account", ["ig_b", "yt_b"])
def test_candidates_from_the_wrong_niche_are_replaced_not_passed_on(fleet, tmp_path, monkeypatch, account):
    """A clip whose only candidate tags are gaming tags must not push #gaming onto this account."""
    call = post_one(fleet, tmp_path, monkeypatch, account, ["#gaming", "#esports", "#gamer"])
    tags = topical(call)
    assert not (tags & {"gaming", "esports", "gamer"}), f"{account} got gaming tags: {sorted(tags)}"
    assert 3 <= len(tags) <= 5 and len(tags & set(LANES[account]["vocab"])) >= 2
