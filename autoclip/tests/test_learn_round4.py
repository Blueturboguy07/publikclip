"""Round 4 of blind testing: `learn update` with learning disabled in settings writes nothing at all
(SELF_IMPROVE.md 3.7 step 1, I1). Not to the learn tables and not to kv either (no `learn:last_update`-style
bookkeeping); the owner who turned learning off gets a database that looks untouched.
"""
from __future__ import annotations

import importlib
import json

import pytest

from loopclock import FakeClock
from selfimprovekit import NOW, History, build_effect_history


@pytest.fixture
def learn():
    return importlib.import_module("autoclip.learn")


@pytest.fixture
def clock(monkeypatch):
    from datetime import timedelta

    return FakeClock(NOW + timedelta(hours=1)).install(monkeypatch)


def all_tables(conn) -> dict[str, list[tuple]]:
    """Every row of every table (sqlite internals excluded), so no table is forgotten."""
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return {n: sorted(tuple(map(repr, r)) for r in conn.execute(f'SELECT * FROM "{n}"')) for n in names}


def write_settings(env, learn_settings):
    """Persist settings into accounts.yaml (JSON is valid YAML), as an owner would, and reload the config."""
    from autoclip import config

    path = env.home / "accounts.yaml"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["settings"] = {"learn": learn_settings}
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return config.load()


def cli(env, *args):
    from autoclip import cli as climod

    return climod.main(["--home", str(env.home), *args])


def test_control_with_learning_on_update_writes_policy_and_bookkeeping(make_env, learn, clock):
    env = make_env()
    build_effect_history(History(env))
    before = all_tables(env.conn)
    out = learn.update(env.conn, env.cfg, NOW)
    assert out["active"] is True
    assert all_tables(env.conn) != before, "with learning on the update has something to write (the test is not vacuous)"


def test_update_with_learning_disabled_in_settings_writes_to_no_table(make_env, learn, clock):
    env = make_env()
    build_effect_history(History(env))
    cfg = write_settings(env, {"enabled": False})
    before = all_tables(env.conn)
    out = learn.update(env.conn, cfg, NOW)
    assert out == {"active": False, "reason": "disabled"} or (out.get("active") is False and out.get("reason") == "disabled")
    assert all_tables(env.conn) == before
    assert env.conn.execute("SELECT COUNT(*) FROM kv WHERE key LIKE 'learn%'").fetchone()[0] == 0


def test_the_cli_update_with_learning_disabled_writes_to_no_table(make_env, learn, clock, capsys):
    env = make_env()
    build_effect_history(History(env))
    write_settings(env, {"enabled": False})
    before = all_tables(env.conn)
    assert cli(env, "learn", "update", "--json") == 0
    capsys.readouterr()
    assert all_tables(env.conn) == before


def test_the_cli_update_without_json_with_learning_disabled_writes_to_no_table(make_env, learn, clock, capsys):
    env = make_env()
    build_effect_history(History(env))
    write_settings(env, {"enabled": False})
    before = all_tables(env.conn)
    assert cli(env, "learn", "update") == 0
    capsys.readouterr()
    assert all_tables(env.conn) == before


def test_update_with_the_off_switch_in_kv_writes_nothing_either(make_env, learn, clock):
    """`autoclip learn off` is the other way to disable learning: the same silence."""
    env = make_env()
    build_effect_history(History(env))
    env.conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('learn:off', '1')")
    env.conn.commit()
    before = all_tables(env.conn)
    out = learn.update(env.conn, env.cfg, NOW)
    assert out["active"] is False
    assert all_tables(env.conn) == before


def test_repeated_updates_with_learning_disabled_leave_the_database_identical(make_env, learn, clock):
    env = make_env()
    build_effect_history(History(env))
    cfg = write_settings(env, {"enabled": False})
    before = all_tables(env.conn)
    for _ in range(3):
        learn.update(env.conn, cfg, NOW)
    assert all_tables(env.conn) == before
