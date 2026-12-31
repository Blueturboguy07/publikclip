"""The caption that is actually handed to the posting layer by the loop (SPEC sections 3, 4, 7).

test_caption.py proves the caption builder in isolation. These tests prove the loop uses it:
a ready clip goes through one pass of the loop (public API and CLI) and the spy at the post()
boundary sees the caption and hashtags that would be typed into the browser.
"""
from __future__ import annotations

import re

import pytest

from conftest import make_campaign
from loopkit import (HOOK, install_post_spy, loop_accounts, neutralize_stages, pick_campaign,
                     run_loop_once, seed_ready_clip)

BANNED = {"fyp", "reels", "explore"}
CANDIDATES_NOISY = ["#fyp", "#Reels", "#podcast", "#startup", "#EXPLORE", "#founder", "#entrepreneur",
                    "#mindset", "#business", "#motivation"]
CANDIDATES_PLENTY = ["#podcast", "#startup", "#founder", "#entrepreneur", "#mindset", "#business",
                     "#motivation", "#growth"]


@pytest.fixture
def env(make_env, monkeypatch, public):
    public.result = False  # nothing may be submitted by accident in these tests
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    return e


def all_tags(call) -> set[str]:
    inline = set(re.findall(r"#(\w+)", str(call["caption"]).lower()))
    return {str(t).lstrip("#").lower() for t in call["hashtags"]} | inline


def post_once(env, monkeypatch, tmp_path, *, platform, candidates, campaign=None, how="api"):
    pick_campaign(env, campaign or make_campaign(
        platforms=["instagram", "youtube"], cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
        required_tags=["#acme", "#ad"], required_mentions=["@acmepod"]))
    video = tmp_path / "ready-clip.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    seed_ready_clip(env, path=video, platform=platform, candidates=candidates)
    spy = install_post_spy(monkeypatch)
    run_loop_once(env, how)
    assert len(spy.calls) == 1, "the loop must post the one ready clip (spy saw no post() call)"
    assert spy.calls[0]["platform"] == platform, \
        "the clip's best_platform decides which account posts it (A16)"
    return spy


@pytest.mark.parametrize("how", ["api", "cli"])
@pytest.mark.parametrize("platform, account", [("instagram", "ig1"), ("youtube", "yt1")])
def test_loop_posts_a_ready_clip_with_the_required_tags_and_mentions(
    env, monkeypatch, tmp_path, platform, account, how
):
    spy = post_once(env, monkeypatch, tmp_path, platform=platform, candidates=CANDIDATES_PLENTY, how=how)
    assert len(spy.calls) == 1, "one ready clip, one allowed account: exactly one post() call"
    call = spy.calls[0]
    assert call["platform"] == platform and call["account_id"] == account
    assert call["idempotency_key"]
    assert {"acme", "ad"} <= all_tags(call)
    assert "@acmepod" in str(call["caption"]).lower()
    assert HOOK.lower() in str(call["caption"]).lower()


@pytest.mark.parametrize("platform", ["instagram", "youtube"])
def test_loop_hands_over_three_to_five_topical_tags(env, monkeypatch, tmp_path, platform):
    spy = post_once(env, monkeypatch, tmp_path, platform=platform, candidates=CANDIDATES_PLENTY)
    (call,) = spy.calls
    topical = all_tags(call) - {"acme", "ad"}
    assert 3 <= len(topical) <= 5, f"topical tags handed to the poster: {sorted(topical)}"


@pytest.mark.parametrize("platform", ["instagram", "youtube"])
def test_loop_never_hands_over_fyp_reels_or_explore(env, monkeypatch, tmp_path, platform):
    spy = post_once(env, monkeypatch, tmp_path, platform=platform, candidates=CANDIDATES_NOISY)
    (call,) = spy.calls
    assert not (all_tags(call) & BANNED)
    assert not re.search(r"#(fyp|reels|explore)\b", str(call["caption"]), re.I)
    assert {"podcast", "startup", "founder"} <= all_tags(call), "good tags must survive the filter"
    assert 3 <= len(all_tags(call) - {"acme", "ad"}) <= 5


def test_loop_keeps_required_tags_when_the_candidates_repeat_them(env, monkeypatch, tmp_path):
    spy = post_once(env, monkeypatch, tmp_path, platform="instagram",
                    candidates=["#ACME", "#Ad", "#podcast", "#startup", "#founder", "#mindset"])
    (call,) = spy.calls
    assert {"acme", "ad"} <= all_tags(call)
    lowered = [str(t).lstrip("#").lower() for t in call["hashtags"]]
    assert len(lowered) == len(set(lowered))
    assert 3 <= len(all_tags(call) - {"acme", "ad"}) <= 5


def test_loop_caption_has_no_em_dash(env, monkeypatch, tmp_path):
    dash = chr(0x2014)
    pick_campaign(env, make_campaign(required_tags=["#acme"], required_mentions=["@acmepod"]))
    video = tmp_path / "dash-clip.mp4"
    video.write_bytes(b"\x00" * 2048)
    seed_ready_clip(env, path=video, hook=f"He quit his job {dash} and never looked back",
                    candidates=CANDIDATES_PLENTY)
    spy = install_post_spy(monkeypatch)
    run_loop_once(env, "api")
    (call,) = spy.calls
    assert dash not in str(call["caption"])
    assert all(dash not in str(t) for t in call["hashtags"])


def test_second_pass_does_not_post_the_same_clip_again(env, monkeypatch, tmp_path):
    spy = post_once(env, monkeypatch, tmp_path, platform="instagram", candidates=CANDIDATES_PLENTY)
    assert len(spy.calls) == 1
    run_loop_once(env, "api")
    assert len(spy.calls) == 1, "a clip that is already posted must not be posted again"
