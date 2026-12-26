"""learn.update: activation, policy moves, bounds, change lines, hysteresis, idempotence (SELF_IMPROVE.md 3.4 to 3.12;
acceptance criteria 2, 4, 5, 8; invariants I2, I5, I6, I7).

The history is a fully crossed synthetic set of settled posts (selfimprovekit.build_effect_history): payouts for half
of them, public view counts for the other half, ages 4 to 12 days. One length bucket, one hook, one caption preset and
one campaign group clearly earn more.
"""
from __future__ import annotations

import importlib
import json
import re
import sqlite3
from datetime import timedelta
from types import SimpleNamespace

import pytest

from conftest import make_campaign
from selfimprovekit import (EM_DASH, HOOKS, LENGTH_PRIOR, NOW, History, all_log_text, build_effect_history, change_lines,
                            foreign_snapshot, policy_rows, read_policy, set_learn_settings)

DIM_APPLIED = ("campaign_group", "length_bucket", "hook_archetype", "caption_preset")


@pytest.fixture
def learn():
    return importlib.import_module("autoclip.learn")


@pytest.fixture
def world(make_env, learn):
    env = make_env()
    h = History(env)
    rows = build_effect_history(h)
    res = learn.update(env.conn, env.cfg, NOW)
    return SimpleNamespace(env=env, h=h, rows=rows, res=res, learn=learn, conn=env.conn, cfg=env.cfg)


def mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs)


def campaign_of(group):
    source = group.split(":")[0]
    return make_campaign(id="probe", source=source, score=5.0,
                         score_factors={"inputs": {"payout_type": group.split(":")[1]}})


def small_history(h, n, *, value=3000, start=100):
    """n settled posts that cycle through the lengths, hooks and caption presets."""
    h.campaign("cr-1", min_views=0)
    for i in range(n):
        h.post("cr-1", age_h=start + i, views=value, duration=[20.0, 34.0, 58.0][i % 3], hook=HOOKS[i % 5],
               caption=["classic", "beast", "hormozi", "minimal", "karaoke-pop"][i % 5])


# ---------------------------------------------------------------------------------------------------------
# cold start and activation (AC 2)
# ---------------------------------------------------------------------------------------------------------
def test_no_posts_at_all_is_a_cold_start_that_writes_no_policy(make_env, learn):
    env = make_env()
    res = learn.update(env.conn, env.cfg, NOW)
    assert res == {"active": False, "reason": "cold_start", "settled": 0}
    assert set(read_policy(env.conn)) <= {"meta"}
    assert change_lines(env.conn) == []
    assert learn.option_overrides(env.conn, env.cfg) == {}


def test_nineteen_settled_posts_is_still_cold_and_unsettled_posts_do_not_count(make_env, learn):
    env = make_env()
    h = History(env)
    small_history(h, 19)
    for i in range(6):
        h.post("cr-1", age_h=10 + i, views=9000)  # views, but not 72 hours old yet
    res = learn.update(env.conn, env.cfg, NOW)
    assert res["active"] is False and res["reason"] == "cold_start" and res["settled"] == 19
    assert set(read_policy(env.conn)) <= {"meta"}
    assert change_lines(env.conn) == []


def test_the_twentieth_settled_post_activates_with_exactly_one_activation_line(make_env, learn):
    env = make_env()
    h = History(env)
    small_history(h, 19)
    learn.update(env.conn, env.cfg, NOW)
    h.post("cr-1", age_h=130, views=3000, duration=34.0, hook="bold_claim", caption="beast")
    res = learn.update(env.conn, env.cfg, NOW)
    assert res["active"] is True and res["settled"] == 20
    expected = ("Learning: active after 20 settled posts (campaign groups, clip length, hook style, caption style). "
                "Pacing and safety gates are never changed.")
    assert change_lines(env.conn).count(expected) == 1
    assert expected in res["changes"]
    assert read_policy(env.conn), "the policy appears at activation"
    learn.update(env.conn, env.cfg, NOW + timedelta(hours=6))
    assert change_lines(env.conn).count(expected) == 1, "the activation line is written once"


def test_a_custom_minimum_from_settings_is_honoured(make_env, learn):
    env = make_env()
    small_history(History(env), 12)
    set_learn_settings(env, min_settled_posts=10)
    assert learn.update(env.conn, env.cfg, NOW)["active"] is True


def test_invalid_settings_fall_back_to_the_defaults(make_env, learn):
    env = make_env()
    small_history(History(env), 12)
    set_learn_settings(env, min_settled_posts=0, explore=7, settle_hours="soon")
    res = learn.update(env.conn, env.cfg, NOW)
    assert res["active"] is False and res["reason"] == "cold_start", "min_settled_posts 0 is invalid, so 20 applies"


def test_going_back_below_the_minimum_pauses_learning_and_restores_the_defaults(world):
    assert world.res["active"] is True
    rows = world.conn.execute("SELECT post_id FROM learn_obs ORDER BY post_id").fetchall()
    # Invalidate all but 19 submissions (an expired submission is a system fault, so those posts stop counting).
    keep = {r["post_id"] for r in rows[:19]}
    for r in rows[19:]:
        world.conn.execute("UPDATE submissions SET status='expired' WHERE post_id=?", (r["post_id"],))
    world.conn.commit()
    res = world.learn.update(world.conn, world.cfg, NOW + timedelta(hours=6))
    assert res == {"active": False, "reason": "cold_start", "settled": 19}
    assert set(read_policy(world.conn)) <= {"meta"}
    assert world.learn.option_overrides(world.conn, world.cfg) == {}
    paused = "Learning: paused, only 19 settled posts (need 20); all choices are back to defaults."
    assert paused in change_lines(world.conn)
    assert world.conn.execute("SELECT COUNT(*) n FROM learn_obs").fetchone()["n"] == 19
    assert keep  # the 19 that stay are still observations


def test_a_disabled_learner_writes_nothing(make_env, learn):
    env = make_env()
    small_history(History(env), 30)
    set_learn_settings(env, enabled=False)
    res = learn.update(env.conn, env.cfg, NOW)
    assert res == {"active": False, "reason": "disabled"}
    assert env.conn.execute("SELECT COUNT(*) n FROM learn_obs").fetchone()["n"] == 0
    assert read_policy(env.conn) == {} and change_lines(env.conn) == []


def test_the_kv_kill_switch_also_disables_update(make_env, learn):
    from autoclip import db

    env = make_env()
    small_history(History(env), 30)
    db.kv_set(env.conn, "learn:off", "1")
    assert learn.enabled(env.conn, env.cfg) is False
    assert learn.update(env.conn, env.cfg, NOW) == {"active": False, "reason": "disabled"}
    db.kv_set(env.conn, "learn:off", "0")
    assert learn.enabled(env.conn, env.cfg) is True


# ---------------------------------------------------------------------------------------------------------
# AC 4: the policy moves toward what earns more, inside the bounds
# ---------------------------------------------------------------------------------------------------------
def test_update_reports_every_settled_post_and_the_per_arm_numbers(world):
    res = world.res
    assert res["active"] is True and res["settled"] == 150
    dims = res["dimensions"]
    assert set(DIM_APPLIED) <= set(dims)
    assert {a: d["n"] for a, d in dims["length_bucket"].items()} == {"15-25": 50, "25-45": 50, "45-75": 50}
    assert all(d["n"] == 30 for d in dims["hook_archetype"].values())
    assert {a: d["n"] for a, d in dims["campaign_group"].items()} == {"contentrewards:cpm": 75, "vyro:cpm": 75}
    for d in dims.values():
        for arm in d.values():
            assert 0.0 <= arm["p_best"] <= 1.0
        assert sum(a["p_best"] for a in d.values()) == pytest.approx(1.0, abs=1e-6)


def test_the_policy_moves_toward_the_clearly_better_arms(world):
    dims = world.res["dimensions"]
    assert dims["length_bucket"]["25-45"]["p_best"] > 0.9
    # 5 hooks with 30 posts each (weights about 0.67): the Beta posterior of 3.4 is wide, so a $1.00 bonus on a $5
    # reference (0.2 reward gap) gives P(best) of about 0.68 for the winner and about 0.08 for each rival. The
    # threshold is the spec's, not 0.9: far above the 0.2 of "no learning" and several times any rival.
    hook = {a: v["p_best"] for a, v in dims["hook_archetype"].items()}
    rivals = [p for a, p in hook.items() if a != "curiosity_gap"]
    assert hook["curiosity_gap"] > 0.6 and hook["curiosity_gap"] > 4 * max(rivals)
    assert dims["campaign_group"]["contentrewards:cpm"]["p_best"] > 0.9
    caption = dims["caption_preset"]
    assert max(caption, key=lambda a: caption[a]["p_best"]) == "hormozi"

    over = world.learn.option_overrides(world.conn, world.cfg)
    weights = over["bucket_weights"]
    assert weights["25-45"] >= 4.0 and weights["25-45"] <= 4.5 + 0.01
    assert weights["25-45"] > 3.0 and weights["15-25"] < 2.0
    assert sum(weights.values()) == pytest.approx(6.0, abs=0.05)
    hooks, captions = over["hook_archetypes"], over["caption_presets"]
    assert len(hooks) == 12 and len(captions) == 12
    assert hooks.count("curiosity_gap") == max(hooks.count(a) for a in set(hooks))
    assert hooks.count("curiosity_gap") >= 4, "share about 0.44 of 12 slots: 4 (one each first) or 5 (plain rounding), uniform would be 2 or 3"
    assert captions.count("hormozi") == max(captions.count(a) for a in set(captions))
    assert len(set(hooks)) == 5 and len(set(captions)) >= 3


def test_every_share_and_multiplier_stays_inside_its_bounds(world):
    dims = world.res["dimensions"]
    priors = {"length_bucket": LENGTH_PRIOR}
    for dim in ("length_bucket", "hook_archetype", "caption_preset"):
        if dim not in dims:
            continue
        arms = dims[dim]
        prior = priors.get(dim) or {a: 1 / len(arms) for a in arms}
        assert sum(a["share"] for a in arms.values()) == pytest.approx(1.0, abs=0.03)
        for name, a in arms.items():
            assert 0.5 * prior[name] - 0.005 <= a["share"] <= 0.5 + 0.5 * prior[name] + 0.005, (dim, name, a)
    for group in ("contentrewards:cpm", "vyro:cpm"):
        mult = world.learn.campaign_multiplier(world.conn, campaign_of(group))
        assert 0.8 <= mult <= 1.25


def test_the_better_campaign_group_is_boosted_and_the_worse_one_is_held_back(world):
    good = world.learn.campaign_multiplier(world.conn, campaign_of("contentrewards:cpm"))
    bad = world.learn.campaign_multiplier(world.conn, campaign_of("vyro:cpm"))
    assert good > 1.0 and bad < 1.0
    assert world.learn.adjusted_score(world.conn, make_campaign(id="x", source="contentrewards", score=8.0)) == pytest.approx(8.0 * good)


def test_applying_the_policy_never_touches_the_stored_campaign_score(world):
    rows = world.conn.execute("SELECT id, score FROM campaigns ORDER BY id").fetchall()
    assert {r["id"]: r["score"] for r in rows} == {"cr-a": 7.0, "vy-b": 6.0}


# ---------------------------------------------------------------------------------------------------------
# the plain "Learning:" lines (3.7)
# ---------------------------------------------------------------------------------------------------------
def test_every_change_line_is_plain_ascii_short_and_prefixed(world):
    lines = world.res["changes"]
    assert lines, "a clear signal must produce changes"
    for line in lines:
        assert line.startswith("Learning: ")
        assert len(line) <= 240
        assert line.isascii() and EM_DASH not in line and "\n" not in line


def test_the_returned_changes_are_the_stored_changes_in_order(world):
    assert change_lines(world.conn) == world.res["changes"]
    assert world.learn.recent_changes(world.conn, NOW - timedelta(days=1)) == world.res["changes"]
    assert world.learn.recent_changes(world.conn, NOW + timedelta(hours=1)) == []


def test_the_length_line_has_old_and_new_weights_p_best_dollars_and_a_post_count(world):
    line = next(l for l in world.res["changes"] if l.startswith("Learning: clip length mix"))
    m = re.fullmatch(r"Learning: clip length mix 15-25 (\d\.\d\d)->(\d\.\d\d), 25-45 (\d\.\d\d)->(\d\.\d\d), "
                     r"45-75 (\d\.\d\d)->(\d\.\d\d) \(best 25-45: P\(best\) (\d\.\d\d), avg \$(\d+\.\d\d) per post vs "
                     r"\$(\d+\.\d\d) for the others, (\d+) posts\)\.", line)
    assert m, line
    old = [float(m[i]) for i in (1, 3, 5)]
    new = [float(m[i]) for i in (2, 4, 6)]
    assert old == [2.0, 3.0, 1.0], "first activation moves from the shipped 2, 3, 1 weights"
    stored = world.learn.option_overrides(world.conn, world.cfg)["bucket_weights"]
    assert new == [pytest.approx(stored[b], abs=0.006) for b in ("15-25", "25-45", "45-75")]
    assert float(m[7]) > 0.9
    best_vals = [r["value"] for r in world.rows if r["length"] == "25-45"]
    other_vals = [r["value"] for r in world.rows if r["length"] != "25-45"]
    assert float(m[8]) == pytest.approx(mean(best_vals), abs=0.05)
    assert float(m[9]) == pytest.approx(mean(other_vals), abs=0.05)
    assert int(m[10]) in (50, 150)


def test_the_hook_and_caption_lines_name_the_winner(world):
    hook = next(l for l in world.res["changes"] if l.startswith("Learning: hook style mix"))
    caption = next(l for l in world.res["changes"] if l.startswith("Learning: caption style mix"))
    assert re.search(r"curiosity_gap 0\.20->\d\.\d\d", hook), hook
    assert "(best curiosity_gap: P(best) " in hook and hook.endswith(" posts).")
    assert "(best hormozi: P(best) " in caption and re.search(r"avg \$\d+\.\d\d vs \$\d+\.\d\d, \d+ posts\)\.$", caption)
    new_cg = float(re.search(r"curiosity_gap 0\.20->(\d\.\d\d)", hook)[1])
    assert new_cg == pytest.approx(world.res["dimensions"]["hook_archetype"]["curiosity_gap"]["share"], abs=0.006)
    assert new_cg > 0.2


def test_campaign_lines_show_old_and_new_multiplier_and_the_dollars(world):
    mult = {g: world.learn.campaign_multiplier(world.conn, campaign_of(g)) for g in ("contentrewards:cpm", "vyro:cpm")}
    for group, m in mult.items():
        lines = [l for l in world.res["changes"] if l.startswith(f"Learning: campaign group {group} ")]
        if abs(m - 1.0) < 0.05:
            assert lines == []
            continue
        assert len(lines) == 1
        found = re.fullmatch(r"Learning: campaign group \S+ priority x1\.00->x(\d\.\d\d) \(avg \$(\d+\.\d\d) per post "
                             r"over (\d+) posts vs \$(\d+\.\d\d) across all groups\)\.", lines[0])
        assert found, lines[0]
        assert float(found[1]) == pytest.approx(m, abs=0.006)
        group_vals = [r["value"] for r in world.rows if r["group"] == group]
        assert float(found[2]) == pytest.approx(mean(group_vals), abs=0.05)
        assert int(found[3]) == 75
    assert any(abs(m - 1.0) >= 0.05 for m in mult.values())


def test_the_stored_multiplier_is_a_bare_number_string(world):
    raw = read_policy(world.conn)["campaign_mult:contentrewards:cpm"]
    assert float(raw) == pytest.approx(world.learn.campaign_multiplier(world.conn, campaign_of("contentrewards:cpm")))
    assert not raw.strip().startswith(("{", "[", '"'))


def test_the_policy_keys_are_the_documented_ones(world):
    keys = set(read_policy(world.conn))
    assert {"bucket_weights", "hook_archetypes", "caption_presets", "campaign_mult:contentrewards:cpm"} <= keys
    assert keys <= {"bucket_weights", "hook_archetypes", "hook_shares", "caption_presets", "caption_shares",
                    "advisory:hour_block", "meta", "campaign_mult:contentrewards:cpm", "campaign_mult:vyro:cpm"}


def test_learn_arms_is_rebuilt_with_the_returned_numbers(world):
    rows = {(r["dimension"], r["arm"]): dict(r) for r in world.conn.execute("SELECT * FROM learn_arms")}
    arm = rows[("length_bucket", "25-45")]
    assert arm["n"] == 50 and arm["p_best"] == pytest.approx(world.res["dimensions"]["length_bucket"]["25-45"]["p_best"])
    assert arm["alpha"] > 0 and arm["beta"] > 0
    assert 0.0 < arm["reward_mean"] < 1.0
    best_vals = [r["value"] for r in world.rows if r["length"] == "25-45"]
    assert arm["value_mean_usd"] == pytest.approx(mean(best_vals), abs=0.05)


# ---------------------------------------------------------------------------------------------------------
# hour of day is advisory only
# ---------------------------------------------------------------------------------------------------------
def test_the_hour_block_is_advisory_and_never_reaches_the_applied_options(make_env, learn):
    env = make_env()
    h = History(env)
    build_effect_history(h, reps=8, hour={"evening": 1.6})
    learn.update(env.conn, env.cfg, NOW)
    adv = json.loads(read_policy(env.conn)["advisory:hour_block"])
    assert adv["arm"] == "evening" and adv["p_best"] >= 0.8 and adv["n"] >= 40
    line = next(l for l in change_lines(env.conn) if "advisory only" in l)
    assert re.fullmatch(r"Learning: advisory only, evening posts \(17:00 to 21:59\) earn most \(P\(best\) \d\.\d\d, "
                        r"\d+ posts vs \d+ others\)\. Pacing is unchanged; edit active_hours yourself if you want to "
                        r"shift\.", line), line
    assert set(learn.option_overrides(env.conn, env.cfg)) <= learn.ALLOWED_OPTION_KEYS
    assert not any(k.startswith("hour") for k in learn.option_overrides(env.conn, env.cfg))


def test_no_advisory_without_a_clear_hour_effect(world):
    assert "advisory:hour_block" not in read_policy(world.conn)
    assert not any("advisory only" in l for l in world.res["changes"])


# ---------------------------------------------------------------------------------------------------------
# thin arms keep their prior
# ---------------------------------------------------------------------------------------------------------
def test_an_arm_with_fewer_than_three_observations_keeps_its_prior_share(make_env, learn):
    env = make_env()
    h = History(env)
    h.campaign("cr-1", min_views=0, cpm=3.0)
    shared = [("curiosity_gap", 3000), ("bold_claim", 3000), ("relatable_pain", 3000), ("pattern_interrupt", 3000)]
    age = 100
    for hook, views in shared:
        for _ in range(12):
            h.post("cr-1", age_h=age, views=views, hook=hook, duration=[20.0, 34.0, 58.0][age % 3])
            age += 1
    for _ in range(2):  # two lucky jackpot posts for a fifth hook
        h.post("cr-1", age_h=age, views=40_000, hook="visual_shock")
        age += 1
    res = learn.update(env.conn, env.cfg, NOW)
    hook = res["dimensions"]["hook_archetype"]
    assert hook["visual_shock"]["n"] == 2
    assert hook["visual_shock"]["share"] <= 0.2 + 0.005, "a thin arm must not be rewarded for two lucky posts"
    assert hook["visual_shock"]["share"] >= 0.1 - 0.005


def test_a_campaign_group_with_fewer_than_five_posts_keeps_multiplier_one(make_env, learn):
    env = make_env()
    h = History(env)
    h.campaign("cr-1", min_views=0)
    h.campaign("cl-1", source="clipster", min_views=0, cpm=9.0)
    for i in range(24):
        h.post("cr-1", age_h=100 + i, views=2000, duration=[20.0, 34.0, 58.0][i % 3], hook=HOOKS[i % 5])
    for i in range(4):
        h.post("cl-1", age_h=100 + i, views=9000)
    res = learn.update(env.conn, env.cfg, NOW)
    assert res["active"] is True
    assert learn.campaign_multiplier(env.conn, campaign_of("clipster:cpm")) == 1.0


# ---------------------------------------------------------------------------------------------------------
# AC 5 through the whole pipeline: a block counts as double evidence of failure
# ---------------------------------------------------------------------------------------------------------
def _arm_row(conn, dim, arm):
    return dict(conn.execute("SELECT * FROM learn_arms WHERE dimension=? AND arm=?", (dim, arm)).fetchone())


def _blocked_world(make_env, learn, blocks):
    env = make_env()
    h = History(env)
    rows = build_effect_history(h, reps=2)
    h.campaign("odd-1", min_views=0)
    pid = h.post("odd-1", age_h=100, views=6000, hook="curiosity_gap", caption="odd_preset", duration=34.0)
    for hours_after in blocks:
        h.event("yt1", NOW - timedelta(hours=100) + timedelta(hours=hours_after), "action_block")
    learn.update(env.conn, env.cfg, NOW)
    return env, pid


def _expected_posterior(env, learn, dim_col, arm):
    obs = env.conn.execute("SELECT * FROM learn_obs WHERE %s IS NOT NULL" % dim_col).fetchall()
    from datetime import datetime

    def w(r):
        age = max((NOW - datetime.fromisoformat(r["posted_at"])).total_seconds() / 86400.0, 0.0)
        return learn.obs_weight(age, bool(r["blocked_after"]))

    pooled = sum(w(r) * r["reward"] for r in obs) / sum(w(r) for r in obs)
    pooled = min(0.98, max(0.02, pooled))
    mine = [r for r in obs if r[dim_col] == arm]
    return learn.posterior([(r["reward"], w(r)) for r in mine], pooled)


@pytest.mark.parametrize("blocks", [[12], [8, 20]], ids=["one block", "two blocks in 24 h"])
def test_a_post_before_a_block_has_reward_zero_and_weight_two_not_four(make_env, learn, blocks):
    env, pid = _blocked_world(make_env, learn, blocks)
    o = dict(env.conn.execute("SELECT * FROM learn_obs WHERE post_id=?", (pid,)).fetchone())
    assert o["blocked_after"] == 1 and o["reward"] == 0.0
    arm = _arm_row(env.conn, "caption_preset", "odd_preset")
    alpha, beta = _expected_posterior(env, learn, "caption_preset", "odd_preset")
    assert arm["alpha"] == pytest.approx(alpha, rel=1e-6)
    assert arm["beta"] == pytest.approx(beta, rel=1e-6)
    weight = learn.obs_weight(100 / 24.0, True)
    assert weight == pytest.approx(2.0 * 0.5 ** ((100 / 24.0) / 14.0)), "weight 2, not 4, however many blocks"
    # reward 0 adds nothing to alpha, so the arm's total mass beyond the prior strength is exactly the weight
    assert arm["alpha"] + arm["beta"] - 5.0 == pytest.approx(weight, rel=1e-6)


def test_a_block_after_24_hours_is_not_double_weight(make_env, learn):
    env, pid = _blocked_world(make_env, learn, [30])
    o = dict(env.conn.execute("SELECT * FROM learn_obs WHERE post_id=?", (pid,)).fetchone())
    assert o["blocked_after"] == 0 and o["reward"] > 0.5
    arm = _arm_row(env.conn, "caption_preset", "odd_preset")
    alpha, beta = _expected_posterior(env, learn, "caption_preset", "odd_preset")
    assert arm["alpha"] == pytest.approx(alpha, rel=1e-6) and arm["beta"] == pytest.approx(beta, rel=1e-6)


def test_a_blocked_post_pulls_its_arm_down_compared_with_the_same_post_unblocked(make_env, learn):
    env_a, _ = _blocked_world(make_env, learn, [12])
    blocked = _arm_row(env_a.conn, "caption_preset", "odd_preset")
    assert blocked["reward_mean"] == pytest.approx(0.0)
    assert blocked["beta"] > blocked["alpha"]


# ---------------------------------------------------------------------------------------------------------
# AC 8 / I6: idempotent, hysteresis, determinism
# ---------------------------------------------------------------------------------------------------------
def test_a_second_update_with_the_same_inputs_writes_nothing_new(world):
    lines_before = change_lines(world.conn)
    policy_before = policy_rows(world.conn)
    arms_before = [tuple(r) for r in world.conn.execute("SELECT * FROM learn_arms ORDER BY dimension, arm")]
    res = world.learn.update(world.conn, world.cfg, NOW)
    assert res["active"] is True and res["changes"] == []
    assert change_lines(world.conn) == lines_before
    assert policy_rows(world.conn) == policy_before, "learn_policy must be byte-identical"
    assert [tuple(r) for r in world.conn.execute("SELECT * FROM learn_arms ORDER BY dimension, arm")] == arms_before


def test_a_few_more_consistent_posts_do_not_churn_the_policy(world):
    lines_before = change_lines(world.conn)
    values_before = read_policy(world.conn)
    for i in range(3):
        world.h.post("cr-a", age_h=100 + i, paid=4.2, sub_status="paid", duration=34.0, hook="curiosity_gap",
                     caption="hormozi")
    res = world.learn.update(world.conn, world.cfg, NOW + timedelta(hours=1))
    assert res["settled"] == 153 and res["changes"] == []
    assert change_lines(world.conn) == lines_before
    for key, value in values_before.items():
        if key != "meta":
            assert read_policy(world.conn)[key] == value


def test_a_real_reversal_in_the_results_moves_the_policy_and_logs_it_from_the_previous_values(world):
    before = world.learn.option_overrides(world.conn, world.cfg)["bucket_weights"]
    build_effect_history(world.h, length={"15-25": 1.2}, hook={"bold_claim": 1.0}, caption={"karaoke-pop": 0.8},
                         group={"vyro:cpm": 0.8}, seed=9)
    res = world.learn.update(world.conn, world.cfg, NOW + timedelta(hours=6))
    assert res["changes"], "a large shift must be written"
    after = world.learn.option_overrides(world.conn, world.cfg)["bucket_weights"]
    assert after != before
    line = next(l for l in res["changes"] if l.startswith("Learning: clip length mix"))
    olds = [float(x) for x in re.findall(r"\d\.\d\d(?=->)", line)]
    assert olds == [pytest.approx(before[b], abs=0.006) for b in ("15-25", "25-45", "45-75")]


def test_two_copies_of_the_same_database_learn_the_same_thing(make_env, learn, tmp_path):
    env = make_env()
    build_effect_history(History(env))
    copy = sqlite3.connect(str(tmp_path / "copy.db"))
    copy.row_factory = sqlite3.Row
    env.conn.backup(copy)
    learn.update(env.conn, env.cfg, NOW)
    learn.update(copy, env.cfg, NOW)
    assert policy_rows(copy) == policy_rows(env.conn)
    assert change_lines(copy) == change_lines(env.conn)
    q = "SELECT dimension, arm, n, alpha, beta, p_best, share FROM learn_arms ORDER BY dimension, arm"
    assert [tuple(r) for r in copy.execute(q)] == [tuple(r) for r in env.conn.execute(q)]


def test_the_sampling_seed_follows_the_documented_rule(make_env, learn, monkeypatch):
    seeds = []
    real = learn.p_best

    def spy(posteriors, seed, draws=4000):
        seeds.append(seed)
        return real(posteriors, seed, draws)

    monkeypatch.setattr(learn, "p_best", spy)
    env = make_env()
    build_effect_history(History(env))
    learn.update(env.conn, env.cfg, NOW)
    assert "length_bucket|150|2026-12-01" in seeds
    assert all(re.fullmatch(r"[a-z_]+\|\d+\|2026-12-01", s) for s in seeds)


def test_update_changes_no_row_in_any_foreign_table(make_env, learn):
    env = make_env()
    h = History(env)
    build_effect_history(h, reps=2)
    h.event("yt1", NOW - timedelta(hours=90), "captcha")
    before = foreign_snapshot(env.conn)
    learn.update(env.conn, env.cfg, NOW)
    assert foreign_snapshot(env.conn) == before


# ---------------------------------------------------------------------------------------------------------
# edge cases
# ---------------------------------------------------------------------------------------------------------
def test_when_no_post_has_a_hook_archetype_the_hook_dimension_is_left_alone(make_env, learn):
    env = make_env()
    h = History(env)
    h.campaign("cr-1", min_views=0)
    for i in range(24):
        h.post("cr-1", age_h=100 + i, views=2000 + 300 * (i % 3), duration=[20.0, 34.0, 58.0][i % 3],
               caption=["classic", "beast", "hormozi"][i % 3])
    res = learn.update(env.conn, env.cfg, NOW)
    assert res["active"] is True
    assert not res["dimensions"].get("hook_archetype")
    assert "hook_archetypes" not in read_policy(env.conn)
    assert "hook_archetypes" not in learn.option_overrides(env.conn, env.cfg)
    assert not any(l.startswith("Learning: hook style") for l in change_lines(env.conn))


def test_a_new_caption_preset_value_becomes_an_arm(make_env, learn):
    env = make_env()
    h = History(env)
    h.campaign("cr-1", min_views=0)
    names = ["classic", "beast", "hormozi", "minimal", "karaoke-pop", "neon-wave"]
    for i in range(36):
        h.post("cr-1", age_h=100 + i, views=3000, duration=[20.0, 34.0, 58.0][i % 3], hook=HOOKS[i % 5],
               caption=names[i % 6])
    res = learn.update(env.conn, env.cfg, NOW)
    assert "neon-wave" in res["dimensions"]["caption_preset"]
    assert res["dimensions"]["caption_preset"]["neon-wave"]["n"] == 6
    pool = learn.option_overrides(env.conn, env.cfg).get("caption_presets")
    assert pool is None or (len(pool) == 12 and len(set(pool)) >= 3)


def test_a_p_best_failure_skips_only_that_dimension_and_is_logged(make_env, learn, monkeypatch):
    real = learn.p_best

    def flaky(posteriors, seed, draws=4000):
        if seed.startswith("hook_archetype|"):
            raise ValueError("alpha must be positive")
        return real(posteriors, seed, draws)

    monkeypatch.setattr(learn, "p_best", flaky)
    env = make_env()
    build_effect_history(History(env))
    res = learn.update(env.conn, env.cfg, NOW)
    assert res["active"] is True
    keys = read_policy(env.conn)
    assert "bucket_weights" in keys and "hook_archetypes" not in keys
    assert not any(l.startswith("Learning: hook style") for l in change_lines(env.conn))
    assert '"level": "error"' in all_log_text(env.cfg)


def test_update_never_raises_and_reports_an_error(make_env, learn):
    env = make_env()
    build_effect_history(History(env), reps=1)
    env.conn.execute("DROP TABLE learn_arms")
    env.conn.commit()
    res = learn.update(env.conn, env.cfg, NOW)
    assert res["active"] is False and "error" in res
    assert '"level": "error"' in all_log_text(env.cfg)


# ---------------------------------------------------------------------------------------------------------
# reset
# ---------------------------------------------------------------------------------------------------------
def test_reset_returns_to_identity_and_keeps_the_change_history(world):
    kept = change_lines(world.conn)
    n = world.learn.reset(world.conn)
    assert isinstance(n, int) and n > 0
    assert world.conn.execute("SELECT COUNT(*) n FROM learn_obs").fetchone()["n"] == 0
    assert world.conn.execute("SELECT COUNT(*) n FROM learn_arms").fetchone()["n"] == 0
    assert set(read_policy(world.conn)) <= {"meta"}
    assert world.learn.option_overrides(world.conn, world.cfg) == {}
    c = make_campaign(id="z", source="contentrewards", score=7.5)
    assert world.learn.adjusted_score(world.conn, c) == 7.5
    lines = change_lines(world.conn)
    assert lines[: len(kept)] == kept
    new = lines[len(kept):]
    assert new == ["Learning: reset (all) by owner; choices are back to defaults."]


def test_reset_of_one_dimension_leaves_the_others_applied(world):
    world.learn.reset(world.conn, "hook_archetype")
    over = world.learn.option_overrides(world.conn, world.cfg)
    assert "hook_archetypes" not in over
    assert "bucket_weights" in over and "caption_presets" in over
    assert world.conn.execute("SELECT COUNT(*) n FROM learn_arms WHERE dimension='hook_archetype'").fetchone()["n"] == 0
    assert "Learning: reset (hook_archetype) by owner; choices are back to defaults." in change_lines(world.conn)


def test_reset_rejects_an_unknown_dimension(world):
    with pytest.raises(ValueError):
        world.learn.reset(world.conn, "not_a_dimension")
    assert read_policy(world.conn), "a refused reset changes nothing"


def test_status_reports_the_active_state_and_the_arms(world):
    st = world.learn.status(world.conn, world.cfg)
    assert st["active"] is True and st["settled"] == 150
    text = json.dumps(st, default=str)
    for name in ("curiosity_gap", "25-45", "hormozi", "contentrewards:cpm"):
        assert name in text
    assert change_lines(world.conn)[-1] in text, "the last change lines are part of the status"
