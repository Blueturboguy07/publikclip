"""The owner-facing side of learning: daily digest lines (section 5, AC 9) and `autoclip learn ...` (4.16, AC 8).

The digest reads the wall clock, so these tests move autoclip's clock with loopclock.FakeClock (fixed NOW).
"""
from __future__ import annotations

import importlib
import json
from datetime import timedelta

import pytest

from loopclock import FakeClock
from selfimprovekit import EM_DASH, NOW, History, build_effect_history, change_lines, read_policy, set_learn_settings


@pytest.fixture
def learn():
    return importlib.import_module("autoclip.learn")


@pytest.fixture
def env(make_env):
    return make_env()


@pytest.fixture
def clock(monkeypatch):
    return FakeClock(NOW + timedelta(hours=1)).install(monkeypatch)


def digest_lines(env):
    from autoclip import digest

    return digest.build(env.conn, env.cfg).splitlines()


def learning_block(lines):
    start = next(i for i, l in enumerate(lines) if l.startswith("Learning: "))
    block = [lines[start]]
    for l in lines[start + 1:]:
        if l.startswith("  - "):
            block.append(l)
        else:
            break
    return block


def small_history(h, n):
    h.campaign("cr-1", min_views=0)
    for i in range(n):
        h.post("cr-1", age_h=100 + i, views=3000, duration=[20.0, 34.0, 58.0][i % 3],
               hook=["curiosity_gap", "bold_claim", "relatable_pain"][i % 3], caption=["classic", "beast", "hormozi"][i % 3])


# ---------------------------------------------------------------------------------------------------------
# digest: Learning line
# ---------------------------------------------------------------------------------------------------------
def test_digest_says_learning_is_off(env, learn, clock):
    set_learn_settings(env, enabled=False)
    assert "Learning: off" in digest_lines(env)


def test_digest_says_how_many_posts_are_still_needed_during_cold_start(env, learn, clock):
    small_history(History(env), 7)
    learn.update(env.conn, env.cfg, NOW)
    assert "Learning: cold start, 7 of 20 settled posts" in digest_lines(env)


def test_digest_lists_the_changes_of_the_last_24_hours(env, learn, clock):
    build_effect_history(History(env))
    res = learn.update(env.conn, env.cfg, NOW)
    block = learning_block(digest_lines(env))
    k = len(res["changes"])
    assert k >= 2
    assert block[0] == f"Learning: active, 150 settled posts, {k} changes in 24 h"
    bullets = block[1:]
    assert len(bullets) == k
    for line in res["changes"]:
        assert "  - " + line[len("Learning: "):] in bullets
    assert all(b.startswith("  - ") and not b.startswith("  - Learning: ") for b in bullets)


def test_digest_says_no_change_once_the_changes_are_older_than_a_day(env, learn, clock):
    build_effect_history(History(env))
    learn.update(env.conn, env.cfg, NOW)
    clock.set(NOW + timedelta(hours=25))
    block = learning_block(digest_lines(env))
    assert block == ["Learning: active, 150 settled posts, no change in 24 h"]


def test_digest_bullets_match_the_changes_after_first_activation(env, learn, clock):
    small_history(History(env), 20)
    res = learn.update(env.conn, env.cfg, NOW)
    clock.set(NOW + timedelta(hours=2))
    block = learning_block(digest_lines(env))
    assert block[0].startswith("Learning: active, 20 settled posts, ")
    assert len(block) - 1 == len(res["changes"])


def test_digest_sits_between_the_clips_ready_line_and_the_errors_line(env, learn, clock):
    build_effect_history(History(env), reps=2)
    learn.update(env.conn, env.cfg, NOW)
    env.cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    (env.cfg.logs_dir / "loop.jsonl").write_text(
        json.dumps({"ts": (NOW + timedelta(minutes=30)).isoformat(), "stage": "loop", "level": "error", "msg": "boom"}) + "\n")
    lines = digest_lines(env)
    clips = next(i for i, l in enumerate(lines) if l.startswith("Clips ready:"))
    errors = next(i for i, l in enumerate(lines) if l.startswith("Errors last 24 h"))
    learning = next(i for i, l in enumerate(lines) if l.startswith("Learning: "))
    selffix = next(i for i, l in enumerate(lines) if l.startswith("Self-fix: "))
    assert clips < learning < errors and clips < selffix < errors


def test_digest_has_no_em_dash_with_learning_active(env, learn, clock):
    build_effect_history(History(env))
    learn.update(env.conn, env.cfg, NOW)
    assert EM_DASH not in "\n".join(digest_lines(env))


# ---------------------------------------------------------------------------------------------------------
# digest.needs_owner: the advisory hour line
# ---------------------------------------------------------------------------------------------------------
def test_the_hour_advisory_reaches_the_owner_in_the_needs_you_list(env, learn):
    from autoclip import digest

    env.conn.execute("INSERT INTO learn_policy(key,value,updated_at) VALUES (?,?,?)",
                     ("advisory:hour_block", json.dumps({"arm": "evening", "p_best": 0.84, "n": 25}), NOW.isoformat()))
    env.conn.commit()
    items = digest.needs_owner(env.conn, env.cfg, NOW)
    assert any("evening" in i for i in items)
    assert all(EM_DASH not in i for i in items)


def test_no_advisory_line_without_the_advisory_row(env, learn):
    from autoclip import digest

    assert not any("evening" in i or "active_hours" in i for i in digest.needs_owner(env.conn, env.cfg, NOW))


# ---------------------------------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------------------------------
def cli(env, *args):
    from autoclip import cli as climod

    return climod.main(["--home", str(env.home), *args])


def test_learn_status_json_reports_the_active_state(env, learn, clock, capsys):
    build_effect_history(History(env))
    learn.update(env.conn, env.cfg, NOW)
    assert cli(env, "learn", "status", "--json") == 0
    data = json.loads(capsys.readouterr().out)
    assert data["active"] is True and data["settled"] == 150
    text = json.dumps(data)
    assert "curiosity_gap" in text and "25-45" in text


def test_learn_status_plain_text_exits_zero(env, learn, clock, capsys):
    assert cli(env, "learn", "status") == 0
    assert capsys.readouterr().out.strip()


def test_learn_update_runs_the_learner_now(env, learn, clock, capsys):
    build_effect_history(History(env), reps=2)
    assert cli(env, "learn", "update", "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["active"] is True and out["settled"] == 60
    assert read_policy(env.conn)


def test_learn_explain_says_no_changes_on_a_fresh_install(env, learn, clock, capsys):
    assert cli(env, "learn", "explain") == 0
    assert "no changes" in capsys.readouterr().out


def test_learn_explain_prints_the_recent_change_lines_oldest_first(env, learn, clock, capsys):
    build_effect_history(History(env))
    learn.update(env.conn, env.cfg, NOW)
    assert cli(env, "learn", "explain") == 0
    printed = [l for l in capsys.readouterr().out.splitlines() if l.startswith("Learning: ")]
    assert printed == change_lines(env.conn)


def test_learn_explain_days_limits_the_window(env, learn, clock, capsys):
    build_effect_history(History(env))
    learn.update(env.conn, env.cfg, NOW)
    clock.set(NOW + timedelta(days=3))
    assert cli(env, "learn", "explain", "--days", "1") == 0
    assert "no changes" in capsys.readouterr().out
    assert cli(env, "learn", "explain", "--days", "5") == 0
    assert "Learning: " in capsys.readouterr().out


def test_learn_reset_without_yes_changes_nothing_and_exits_2(env, learn, clock, capsys):
    build_effect_history(History(env))
    learn.update(env.conn, env.cfg, NOW)
    before = read_policy(env.conn)
    assert cli(env, "learn", "reset") == 2
    assert read_policy(env.conn) == before
    assert capsys.readouterr().out.strip(), "it prints what would be deleted"


def test_learn_reset_yes_returns_to_identity(env, learn, clock):
    build_effect_history(History(env))
    learn.update(env.conn, env.cfg, NOW)
    assert cli(env, "learn", "reset", "--yes") == 0
    assert learn.option_overrides(env.conn, env.cfg) == {}
    assert set(read_policy(env.conn)) <= {"meta"}
    assert any("reset (all)" in l for l in change_lines(env.conn))


def test_learn_reset_one_dimension(env, learn, clock):
    build_effect_history(History(env))
    learn.update(env.conn, env.cfg, NOW)
    assert cli(env, "learn", "reset", "--dimension", "hook_archetype", "--yes") == 0
    over = learn.option_overrides(env.conn, env.cfg)
    assert "hook_archetypes" not in over and "bucket_weights" in over


def test_learn_reset_with_a_bad_dimension_exits_1(env, learn, clock):
    assert cli(env, "learn", "reset", "--dimension", "colour", "--yes") == 1


def test_learn_off_and_on_flip_the_kill_switch(env, learn, clock):
    from autoclip import db

    assert cli(env, "learn", "off") == 0
    assert db.kv_get(env.conn, "learn:off") == "1"
    assert learn.enabled(env.conn, env.cfg) is False
    assert cli(env, "learn", "on") == 0
    assert learn.enabled(env.conn, env.cfg) is True
