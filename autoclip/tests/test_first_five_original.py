"""SPEC Addendum A: "First 5 posts per account use the most original clips."

The loop is given several ready clips for one account. While the account has fewer than 5
published posts it must pick the clip with the most information-adding layers (storyline edit,
context card, voiceover; the `originality` list on the clip), even when a less original clip scores
higher. From the sixth post on, the highest score wins. Judged through what the loop hands to post().
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from conftest import make_campaign
from loopclock import FakeClock
from loopkit import (install_post_spy, loop_accounts, neutralize_stages, pick_campaign, run_loop_once,
                     seed_ready_clip, utcnow)

ONE = ["context_card"]
TWO = ["storyline_edit", "context_card"]
THREE = ["storyline_edit", "context_card", "voiceover"]


@pytest.fixture
def env(make_env, monkeypatch, public):
    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    pick_campaign(e, make_campaign(platforms=["instagram"], cpm_by_platform={"instagram": 3.0},
                                   required_tags=["#acme"], required_mentions=["@acmepod"]))
    return e


def ready(env, tmp_path, name, score, originality):
    path = tmp_path / f"{name}.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
    cid = seed_ready_clip(env, path=path, platform="instagram")
    payload = json.loads(env.rows("SELECT json FROM clips WHERE id=?", (cid,))[0][0])
    payload.update(score=float(score), originality=list(originality), phash=f"ph-{name}")
    env.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(payload), float(score), cid))
    env.conn.commit()
    return path


def prior_posts(env, tmp_path, count):
    """`count` earlier published posts on ig1, on days that do not touch today's cap."""
    for i in range(count):
        path = ready(env, tmp_path, f"old-{i}", 50, ONE)
        env.seed.post("ig1", utcnow() - timedelta(days=2 + i), key=f"old-key-{i}", video_path=str(path))


def picked(env, tmp_path, monkeypatch):
    spy = install_post_spy(monkeypatch)
    run_loop_once(env)
    assert len(spy.calls) == 1, f"the loop must post one clip, saw {len(spy.calls)}"
    assert spy.calls[0]["account_id"] == "ig1"
    return spy.calls[0]["video_path"]


@pytest.mark.parametrize("prior", [0, 1, 4])
def test_first_five_posts_take_the_most_original_clip_over_the_higher_score(env, tmp_path, monkeypatch, prior):
    prior_posts(env, tmp_path, prior)
    ready(env, tmp_path, "high-score-plain", 95, ONE)
    original = ready(env, tmp_path, "low-score-original", 60, TWO)
    ready(env, tmp_path, "mid", 75, ONE)
    assert str(picked(env, tmp_path, monkeypatch)) == str(original), \
        f"post {prior + 1} of the first five must use the clip with the most information-adding layers"


@pytest.mark.parametrize("prior", [0, 3])
def test_most_layers_wins_even_against_a_two_layer_clip_with_a_better_score(env, tmp_path, monkeypatch, prior):
    prior_posts(env, tmp_path, prior)
    ready(env, tmp_path, "two-layers-high", 92, TWO)
    most = ready(env, tmp_path, "three-layers-low", 55, THREE)
    assert str(picked(env, tmp_path, monkeypatch)) == str(most)


def test_equal_layers_in_the_first_five_fall_back_to_the_higher_score(env, tmp_path, monkeypatch):
    ready(env, tmp_path, "two-layers-weak", 61, TWO)
    best = ready(env, tmp_path, "two-layers-strong", 88, TWO)
    ready(env, tmp_path, "one-layer-strongest", 99, ONE)
    assert str(picked(env, tmp_path, monkeypatch)) == str(best)


@pytest.mark.parametrize("prior", [5, 6, 9])
def test_from_the_sixth_post_the_higher_score_wins(env, tmp_path, monkeypatch, prior):
    prior_posts(env, tmp_path, prior)
    top = ready(env, tmp_path, "high-score-plain", 95, ONE)
    ready(env, tmp_path, "low-score-original", 60, TWO)
    ready(env, tmp_path, "mid", 75, ONE)
    assert str(picked(env, tmp_path, monkeypatch)) == str(top), \
        f"post {prior + 1} onward picks by score, not by layer count"


def test_the_first_five_rule_counts_each_account_on_its_own(make_env, monkeypatch, tmp_path, public):
    """ig1 has five posts behind it (so it picks by score); yt1 has none (so it picks by originality)."""
    public.result = False
    e = make_env(loop_accounts())
    neutralize_stages(monkeypatch)
    pick_campaign(e, make_campaign(platforms=["instagram", "youtube"],
                                   cpm_by_platform={"instagram": 3.0, "youtube": 3.0},
                                   required_tags=["#acme"], required_mentions=["@acmepod"]))
    prior_posts(e, tmp_path, 5)

    def yt_clip(name, score, layers):
        path = tmp_path / f"{name}.mp4"
        path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2048)
        cid = seed_ready_clip(e, path=path, platform="youtube")
        payload = json.loads(e.rows("SELECT json FROM clips WHERE id=?", (cid,))[0][0])
        payload.update(score=float(score), originality=list(layers), best_platform="youtube", phash=f"ph-{name}")
        e.conn.execute("UPDATE clips SET json=?, score=? WHERE id=?", (json.dumps(payload), float(score), cid))
        e.conn.commit()
        return path

    ig_top = ready(e, tmp_path, "ig-high-score-plain", 95, ONE)
    ready(e, tmp_path, "ig-low-score-original", 60, TWO)
    yt_plain = yt_clip("yt-high-score-plain", 94, ONE)
    yt_original = yt_clip("yt-low-score-original", 58, TWO)

    clock = FakeClock(utcnow()).install(monkeypatch)
    spy = install_post_spy(monkeypatch)
    run_loop_once(e)
    clock.advance(timedelta(hours=1))  # clear of the 15 minute machine-wide gap and its jitter
    run_loop_once(e)
    by_account = {c["account_id"]: str(c["video_path"]) for c in spy.calls}
    assert by_account.get("ig1") == str(ig_top)
    assert by_account.get("yt1") == str(yt_original)
    assert str(yt_plain) not in by_account.values()
