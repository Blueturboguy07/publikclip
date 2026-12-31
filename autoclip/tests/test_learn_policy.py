"""What the loop reads: identity when off or cold, bounded application, gates win (SELF_IMPROVE.md 3.6, 3.9, 3.11;
acceptance criteria 1, 6, 7; invariants I1, I3, I4).

Policy rows are written straight into learn_policy with the documented key names, so these tests judge the loop-side
helpers independently of how `update` computes a policy.
"""
from __future__ import annotations

import importlib
import json
from datetime import timedelta

import pytest

from conftest import make_campaign
from selfimprovekit import NOW, History, set_learn_settings

VALID_POLICY = {
    "bucket_weights": {"15-25": 1.0, "25-45": 4.5, "45-75": 0.5},
    "hook_archetypes": ["curiosity_gap", "bold_claim", "curiosity_gap", "relatable_pain", "curiosity_gap", "pattern_interrupt",
                        "curiosity_gap", "visual_shock", "curiosity_gap", "bold_claim", "curiosity_gap", "relatable_pain"],
    "caption_presets": ["hormozi", "classic", "hormozi", "beast", "hormozi", "minimal", "hormozi", "karaoke-pop",
                        "hormozi", "classic", "hormozi", "beast"],
}


@pytest.fixture
def learn():
    return importlib.import_module("autoclip.learn")


@pytest.fixture
def env(make_env):
    return make_env()


def put(conn, key, value, raw=False):
    text = value if raw else json.dumps(value)
    conn.execute("INSERT OR REPLACE INTO learn_policy(key,value,updated_at) VALUES (?,?,?)", (key, text, NOW.isoformat()))
    conn.commit()


def put_valid(conn, mult=("contentrewards:cpm", 1.2)):
    for k, v in VALID_POLICY.items():
        put(conn, k, v)
    put(conn, f"campaign_mult:{mult[0]}", str(mult[1]), raw=True)


def camp(**over):
    base = dict(id="probe", source="contentrewards", score=7.5)
    base.update(over)
    return make_campaign(**base)


# ---------------------------------------------------------------------------------------------------------
# AC 1 / I1: identity when there is no usable policy
# ---------------------------------------------------------------------------------------------------------
def test_with_an_empty_policy_every_helper_is_the_identity(env, learn):
    c = camp(score=7.5)
    assert learn.campaign_multiplier(env.conn, c) == 1.0
    assert learn.adjusted_score(env.conn, c) == 7.5
    assert learn.option_overrides(env.conn, env.cfg) == {}


@pytest.mark.parametrize("score", [0.0, -2.0])
def test_a_zero_or_negative_score_is_always_zero(env, learn, score):
    put_valid(env.conn)
    assert learn.adjusted_score(env.conn, camp(score=score)) == 0.0


def _go_off_by_settings(env, learn):
    set_learn_settings(env, enabled=False)


def _go_off_by_kv(env, learn):
    from autoclip import db

    db.kv_set(env.conn, "learn:off", "1")


def _go_garbage(env, learn):
    env.conn.execute("DELETE FROM learn_policy")
    put(env.conn, "bucket_weights", "not json{", raw=True)
    put(env.conn, "hook_archetypes", "{\"a\": 1}", raw=True)   # valid JSON, wrong shape
    put(env.conn, "caption_presets", "[1, 2, 3]", raw=True)   # a pool of numbers
    put(env.conn, "campaign_mult:contentrewards:cpm", "abc", raw=True)


def _go_reset(env, learn):
    learn.reset(env.conn)


@pytest.mark.parametrize("how", [_go_off_by_settings, _go_off_by_kv, _go_garbage, _go_reset],
                         ids=["off by settings", "off by kv switch", "garbage rows", "after reset"])
def test_identity_holds_off_garbage_and_after_reset_even_with_stale_policy_rows(env, learn, how):
    put_valid(env.conn)
    how(env, learn)
    c = camp(score=7.5)
    assert learn.option_overrides(env.conn, env.cfg) == {}
    assert learn.adjusted_score(env.conn, c) == 7.5
    assert learn.campaign_multiplier(env.conn, c) == 1.0


def test_a_helper_survives_a_missing_policy_table(env, learn):
    env.conn.execute("DROP TABLE learn_policy")
    env.conn.commit()
    assert learn.option_overrides(env.conn, env.cfg) == {}
    assert learn.adjusted_score(env.conn, camp(score=6.0)) == 6.0


def test_one_garbage_key_does_not_poison_the_other_keys(env, learn):
    put_valid(env.conn)
    put(env.conn, "hook_archetypes", "][", raw=True)
    over = learn.option_overrides(env.conn, env.cfg)
    assert "hook_archetypes" not in over
    assert over["bucket_weights"] == VALID_POLICY["bucket_weights"]
    assert over["caption_presets"] == VALID_POLICY["caption_presets"]


def test_settings_are_read_at_call_time_not_cached(env, learn):
    put_valid(env.conn)
    assert learn.option_overrides(env.conn, env.cfg) != {}
    set_learn_settings(env, enabled=False)
    assert learn.enabled(env.conn, env.cfg) is False
    assert learn.option_overrides(env.conn, env.cfg) == {}
    set_learn_settings(env, enabled=True)
    assert learn.enabled(env.conn, env.cfg) is True
    assert learn.option_overrides(env.conn, env.cfg) != {}


def test_learning_is_on_by_default(env, learn):
    assert learn.enabled(env.conn, env.cfg) is True


# ---------------------------------------------------------------------------------------------------------
# AC 6 / I3: only three option keys, nothing else
# ---------------------------------------------------------------------------------------------------------
def test_option_overrides_returns_the_stored_values_and_only_the_three_allowed_keys(env, learn):
    put_valid(env.conn)
    # Rows that must never turn into pipeline options, whatever someone (or a bug) stored:
    for key, value in {"min_length_s": 5, "max_length_s": 999, "known_phashes": ["x"], "phash_max_distance": 99,
                       "two_layer_share": 1.0, "max_clips": 1000, "vo": True, "advisory:hour_block": {"arm": "evening"},
                       "hook_shares": {"curiosity_gap": 0.4}, "caption_shares": {"hormozi": 0.4}}.items():
        put(env.conn, key, value)
    over = learn.option_overrides(env.conn, env.cfg)
    assert set(over) == {"bucket_weights", "hook_archetypes", "caption_presets"}
    assert set(over) <= set(learn.ALLOWED_OPTION_KEYS)
    assert over["bucket_weights"] == VALID_POLICY["bucket_weights"]
    assert over["hook_archetypes"] == VALID_POLICY["hook_archetypes"]
    assert over["caption_presets"] == VALID_POLICY["caption_presets"]


def test_clip_options_gain_only_the_three_keys_and_every_other_option_is_unchanged(env, learn):
    from autoclip import clip

    c = make_campaign(id="cr-1", brief_text="Clips must be between 30 and 60 seconds long. Add captions.")
    env.seed.campaign(c)
    env.conn.execute("INSERT INTO clips(id,campaign_id,source_sha256,path,json,score,status,created_at) VALUES (?,?,?,?,?,?,?,?)",
                     ("k1", "cr-1", "sha-k1", "/tmp/k1.mp4", json.dumps({"id": "k1", "phash": "ab12cd34ef56ab12"}),
                      80.0, "posted", NOW.isoformat()))
    # known_phashes lists posted clips only: give k1 a published post row.
    env.conn.execute("INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id,"
                     " verified_public, short_confirmed, posted_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     ("k1", "ig1", "instagram", "k1-key", "published", "https://www.instagram.com/reel/K1/", "K1",
                      1, 1, NOW.isoformat()))
    env.conn.commit()
    baseline = clip.build_options(env.conn, env.cfg, c)
    assert baseline["min_length_s"] == 30.0 and baseline["max_length_s"] == 60.0
    assert baseline["known_phashes"] == ["ab12cd34ef56ab12"]
    assert not set(baseline) & set(learn.ALLOWED_OPTION_KEYS), "with no policy the options carry no learned key"

    put_valid(env.conn)
    learned = clip.build_options(env.conn, env.cfg, c)
    assert set(learned) - set(baseline) == {"bucket_weights", "hook_archetypes", "caption_presets"}
    assert {k: v for k, v in learned.items() if k not in learn.ALLOWED_OPTION_KEYS} == baseline
    assert learned["bucket_weights"] == VALID_POLICY["bucket_weights"]
    assert learned["min_length_s"] == 30.0 and learned["max_length_s"] == 60.0
    assert learned["known_phashes"] == baseline["known_phashes"]


def test_clip_options_are_exactly_the_old_options_when_learning_is_off(env, learn):
    from autoclip import clip

    c = make_campaign(id="cr-1")
    env.seed.campaign(c)
    baseline = clip.build_options(env.conn, env.cfg, c)
    put_valid(env.conn)
    set_learn_settings(env, enabled=False)
    assert clip.build_options(env.conn, env.cfg, c) == baseline


def test_a_learned_value_cannot_loosen_a_brief_limit(env, learn):
    from autoclip import clip

    c = make_campaign(id="cr-1", brief_text="Maximum 45 seconds please.")
    env.seed.campaign(c)
    put_valid(env.conn)
    put(env.conn, "max_length_s", 300)
    opts = clip.build_options(env.conn, env.cfg, c)
    assert opts["max_length_s"] == 45.0


# ---------------------------------------------------------------------------------------------------------
# campaign order (loop.work_order)
# ---------------------------------------------------------------------------------------------------------
def lane_world(env, specs):
    """specs: list of (id, source, score, status). All in one lane so only the order inside it matters."""
    from autoclip import clipsterbrief, db

    h = History(env)
    for cid, source, score, status in specs:
        c = h.campaign(cid, source=source, score=score, status=status, ends_at="2026-12-20T00:00:00+00:00")
        if source == "clipster":
            # CB1: Clipster campaigns need a complete public brief snapshot to stay eligible in work_order.
            c.score_factors["clipster_brief"] = clipsterbrief.snapshot([], complete=True)
            db.save_campaign(h.conn, c, status=status)
    return h


def order(env):
    from autoclip import loop

    return [c.id for _lane, _rank, c in loop.work_order(env.conn, env.cfg, NOW, accounts=[], no_account_filter=True)]


def test_a_learned_multiplier_can_reorder_campaigns_inside_a_lane(env, learn):
    lane_world(env, [("cr-9", "contentrewards", 7.0, "open"), ("vy-9", "vyro", 7.4, "open")])
    assert order(env) == ["vy-9", "cr-9"], "baseline: the higher raw score first"
    put(env.conn, "campaign_mult:contentrewards:cpm", "1.2", raw=True)   # 7.0 * 1.2 = 8.4
    put(env.conn, "campaign_mult:vyro:cpm", "0.85", raw=True)            # 7.4 * 0.85 = 6.29
    assert order(env) == ["cr-9", "vy-9"]
    from autoclip import loop

    ranked = loop.work_order(env.conn, env.cfg, NOW, accounts=[], no_account_filter=True)
    adjusted = {c.id: learn.adjusted_score(env.conn, c) for _lane, _rank, c in ranked}
    assert adjusted["cr-9"] == pytest.approx(8.4) and adjusted["vy-9"] == pytest.approx(6.29)


def test_the_lane_cut_is_applied_after_the_learned_reorder(env, learn):
    specs = [(f"cl-{i}", "clipster", 10.0 - 0.1 * i, "open") for i in range(5)] + [("cr-low", "contentrewards", 8.2, "open")]
    lane_world(env, specs)
    assert order(env) == ["cl-0", "cl-1", "cl-2", "cl-3", "cl-4"], "baseline cut keeps the five best raw scores"
    put(env.conn, "campaign_mult:contentrewards:cpm", "1.25", raw=True)  # 8.2 * 1.25 = 10.25, now the best
    got = order(env)
    assert got[0] == "cr-low" and len(got) == 5
    assert "cl-4" not in got, "the weakest of the old five falls out of the per-lane cut"


def test_the_stored_campaign_score_is_never_modified(env, learn):
    lane_world(env, [("cr-9", "contentrewards", 7.0, "open"), ("vy-9", "vyro", 7.4, "open")])
    put(env.conn, "campaign_mult:contentrewards:cpm", "1.2", raw=True)
    order(env)
    scores = {r["id"]: r["score"] for r in env.conn.execute("SELECT id, score FROM campaigns")}
    assert scores == {"cr-9": 7.0, "vy-9": 7.4}


@pytest.mark.parametrize("status, score", [("gated", 9.0), ("done", 9.0), ("open", 0.0)])
def test_a_gated_done_or_zero_score_campaign_never_appears_whatever_the_multiplier(env, learn, status, score):
    lane_world(env, [("cr-gate", "contentrewards", score, status), ("vy-ok", "vyro", 5.0, "open")])
    put(env.conn, "campaign_mult:contentrewards:cpm", "1.25", raw=True)
    assert order(env) == ["vy-ok"]


def test_the_order_without_policy_is_the_plain_score_order(env, learn):
    scores = [("a", 3.1), ("b", 9.4), ("c", 6.6), ("d", 7.7), ("e", 1.2), ("f", 5.0)]
    lane_world(env, [(i, "clipster", s, "open") for i, s in scores])
    assert order(env) == [i for i, _s in sorted(scores, key=lambda t: -t[1])][:5]


def test_the_work_order_is_identical_when_learning_is_off(env, learn):
    lane_world(env, [("cr-9", "contentrewards", 7.0, "open"), ("vy-9", "vyro", 7.4, "open")])
    baseline = order(env)
    put(env.conn, "campaign_mult:contentrewards:cpm", "1.25", raw=True)
    set_learn_settings(env, enabled=False)
    assert order(env) == baseline


# ---------------------------------------------------------------------------------------------------------
# I4: pacing and account gates do not move
# ---------------------------------------------------------------------------------------------------------
def test_next_slot_and_account_ready_do_not_change_with_a_policy_present(env, learn):
    from autoclip import loop
    from autoclip.post import pacing

    h = History(env)
    h.campaign("cr-1")
    for hours_ago in (30, 9, 2):
        h.post("cr-1", age_h=hours_ago, account="ig1", platform="instagram", views=3000)
    h.event("ig2", NOW - timedelta(hours=5), "action_block")

    def snapshot():
        out = {}
        for a in env.cfg.accounts:
            out[a.id] = (pacing.next_slot(env.conn, env.cfg, a.id, NOW), loop.account_ready(env.conn, env.cfg, a, NOW))
        return out

    snapshot()  # warm: pacing stores its one-decimal jitter on the first call, so compare stored state with stored state
    before = snapshot()
    assert snapshot() == before, "stable without any policy, so a difference below is the policy's"
    put_valid(env.conn)
    put(env.conn, "campaign_mult:vyro:cpm", "0.8", raw=True)
    assert snapshot() == before
