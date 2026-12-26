"""Round 2 of blind testing: learning must be the identity whenever it is switched off, whoever asks and however
(SELF_IMPROVE.md 3.6, I1, I4). `settings.learn.enabled: false` lives in accounts.yaml; a caller that holds only a fresh
database connection, with no cfg, must still get the unadjusted value.
"""
from __future__ import annotations

import importlib
import json

import pytest

from conftest import make_campaign
from selfimprovekit import NOW

MULT = 1.2


@pytest.fixture
def learn():
    return importlib.import_module("autoclip.learn")


def campaign(score=7.5):
    return make_campaign(id="probe", source="contentrewards", score=score)


def put_multiplier(conn, group="contentrewards:cpm", value=MULT):
    conn.execute("INSERT OR REPLACE INTO learn_policy(key,value,updated_at) VALUES (?,?,?)",
                 (f"campaign_mult:{group}", str(value), NOW.isoformat()))
    conn.commit()


def write_settings(env, learn_settings):
    """Persist settings into accounts.yaml (JSON is valid YAML), as an owner would, and reload the config."""
    from autoclip import config

    path = env.home / "accounts.yaml"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["settings"] = {"learn": learn_settings}
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return config.load()


def fresh_connection(cfg):
    from autoclip import db

    return db.connect(cfg)


def test_control_with_learning_on_a_fresh_connection_gets_the_stored_multiplier(make_env, learn):
    env = make_env()
    put_multiplier(env.conn)
    conn = fresh_connection(env.cfg)
    c = campaign()
    assert learn.campaign_multiplier(conn, c) == pytest.approx(MULT)
    assert learn.adjusted_score(conn, c) == pytest.approx(c.score * MULT)


def test_a_fresh_connection_without_cfg_sees_learning_disabled_in_settings(make_env, learn):
    env = make_env()
    put_multiplier(env.conn)
    cfg = write_settings(env, {"enabled": False})
    assert cfg.settings["learn"]["enabled"] is False
    conn = fresh_connection(cfg)
    c = campaign()
    assert learn.campaign_multiplier(conn, c) == 1.0
    assert learn.adjusted_score(conn, c) == c.score


def test_the_same_holds_when_the_cfg_is_passed(make_env, learn):
    env = make_env()
    put_multiplier(env.conn)
    cfg = write_settings(env, {"enabled": False})
    conn = fresh_connection(cfg)
    c = campaign()
    assert learn.campaign_multiplier(conn, c, cfg) == 1.0
    assert learn.adjusted_score(conn, c, cfg) == c.score


def test_turning_it_back_on_in_settings_restores_the_multiplier(make_env, learn):
    env = make_env()
    put_multiplier(env.conn)
    write_settings(env, {"enabled": False})
    cfg = write_settings(env, {"enabled": True})
    conn = fresh_connection(cfg)
    assert learn.campaign_multiplier(conn, campaign()) == pytest.approx(MULT)


def test_a_connection_that_checked_a_different_setting_earlier_does_not_leak_it(make_env, learn):
    """Two homes in one process: an 'off' answer remembered for one connection must not silence another."""
    env = make_env()
    put_multiplier(env.conn)
    off_cfg = write_settings(env, {"enabled": False})
    off_conn = fresh_connection(off_cfg)
    assert learn.campaign_multiplier(off_conn, campaign()) == 1.0
    on_cfg = write_settings(env, {"enabled": True})
    on_conn = fresh_connection(on_cfg)
    assert learn.campaign_multiplier(on_conn, campaign()) == pytest.approx(MULT)


def test_a_zero_score_stays_zero_whatever_the_settings(make_env, learn):
    env = make_env()
    put_multiplier(env.conn, value=1.25)
    conn = fresh_connection(write_settings(env, {"enabled": False}))
    assert learn.adjusted_score(conn, campaign(score=0.0)) == 0.0
