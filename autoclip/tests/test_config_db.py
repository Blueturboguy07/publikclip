"""Config and DB contract basics the other suites rely on."""
from __future__ import annotations

import sqlite3

import pytest

from conftest import make_campaign

TABLES = {"campaigns", "sources", "clips", "posts", "submissions", "metrics", "account_events"}


def test_config_reads_home_target_and_deadline(make_env):
    env = make_env()
    assert str(env.cfg.target_usd).startswith("334")
    assert str(env.cfg.deadline)[:10] == "2026-12-16"
    assert str(env.home) in str(getattr(env.cfg, "home", getattr(env.cfg, "autoclip_home", env.home)))


def test_db_connect_creates_the_contract_tables_in_state_db(make_env):
    env = make_env()
    names = {r[0] for r in env.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLES <= names
    assert (env.home / "state.db").exists()


def test_db_uses_wal(make_env):
    env = make_env()
    assert str(env.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"


def test_idempotency_key_is_unique(make_env):
    env = make_env()
    env.seed.campaign(make_campaign())
    env.seed.post("ig1", None, key="dup-key", status="unknown")
    with pytest.raises(sqlite3.IntegrityError):
        env.seed.post("ig1", None, key="dup-key", status="unknown")


def test_one_submission_per_post(make_env):
    env = make_env()
    env.seed.campaign(make_campaign(id="cr-1"))
    env.seed.campaign(make_campaign(id="cr-2"))
    pid = env.seed.post("ig1", None)
    env.seed.submission(pid, "cr-1")
    with pytest.raises(sqlite3.IntegrityError):
        env.seed.submission(pid, "cr-2")
