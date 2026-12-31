"""SF2: one loop pass, real Clipster sync, and remote status."""
from contextlib import contextmanager
from datetime import timedelta
import importlib
from pathlib import Path
from tempfile import mkdtemp

import pytest
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import connections, db, remote, submit, track
from autoclip.submit import session_keepalive
from autoclip.submit._profile_auth import JsonApiAdapter
from loopclock import FakeClock
from loopkit import run_loop_once
from test_marketplace_integrations import RouteMockApiClient
from test_remote_visibility import NOW, world

REAL_TRACK = track.run

clipster = importlib.import_module("autoclip.submit.sync_clipster")
vyro = importlib.import_module("autoclip.submit.sync_vyro")
cr = importlib.import_module("autoclip.submit.sync_cr")
KEY = "sync_clipster:last_synced_at"
MARKET = "marketplace:clipster"
SUBMISSIONS = "/submissions/submission-requests?limit=50&page=1&sort=-campaign"


def wire(monkeypatch, env, lock_error=False):
    profile = env.home / "profiles" / "clipster"
    profile.mkdir(parents=True, exist_ok=True)
    connections._save(env.conn, connections.Connection(
        marketplace="clipster", profile_dir=str(profile), status="connected", detail="ok"))
    api = RouteMockApiClient({
        ("GET", SUBMISSIONS): {"submission_requests": []},
        ("GET", "/users/statistics"): {"wallet_balance": 47.5},
    })
    events = []

    @contextmanager
    def lock(home, key, *, wait_seconds=600.0):
        events.append(("lock", home, key, wait_seconds))
        if lock_error:
            raise clipster.B.ProfileBusy("Clipster profile being read")
        yield
        events.append(("unlock", key))

    def open_profile(_cfg, *_args, **_kwargs):
        events.append(("profile",))
        return JsonApiAdapter(api, "https://api.clipster.com"), None

    monkeypatch.setattr(clipster.B, "browser_locks", lock)
    monkeypatch.setattr(clipster, "build_clipster_client", open_profile)
    return events, api


def check_spacing(make_env, monkeypatch, tmp_path, now, elapsed):
    env = make_env(home_name=Path(mkdtemp(prefix="sf2-", dir=tmp_path)).name)
    try:
        previous = (now - timedelta(seconds=elapsed)).isoformat()
        db.kv_set(env.conn, KEY, previous)
        events, api = wire(monkeypatch, env)
        clipster.sync_clipster(env.conn, env.cfg, force=False, now=now)
        if elapsed >= 1800:
            assert db.kv_time(env.conn, KEY) == now, "SF2: eligible sync updates the success time"
            assert events == [("lock", env.home, MARKET, 5.0), ("profile",), ("unlock", MARKET)]
            assert [request[1].split(".com", 1)[-1] for request in api.calls] == [SUBMISSIONS, "/users/statistics"]
        else:
            assert db.kv_get(env.conn, KEY) == previous and not events and not api.calls, "SF2: no profile access before 1800 seconds"
    finally:
        env.conn.close()


@pytest.mark.parametrize("elapsed", [1799, 1800, 1801])
def test_sf2_sync_spacing(make_env, monkeypatch, tmp_path, elapsed):
    check_spacing(make_env, monkeypatch, tmp_path, NOW, elapsed)


@seed(4102)
@settings(max_examples=14, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.integers(0, 3600))
def test_sf2_spacing_property(make_env, monkeypatch, tmp_path, elapsed):
    with monkeypatch.context() as patch:
        check_spacing(make_env, patch, tmp_path, NOW, elapsed)


@pytest.mark.parametrize("obstacle", ["pause", "stop", "login", "lock"])
def test_sf2_guard_then_recovery(world, monkeypatch, obstacle):
    env = world.env
    events, api = wire(monkeypatch, env, lock_error=obstacle == "lock")
    if obstacle == "pause":
        pause = env.touch_pause()
    elif obstacle == "stop":
        env.seed.event(MARKET, NOW, "login_required", "sign in before syncing")
    elif obstacle == "login":
        session_keepalive.record_needs_login_backoff(env.conn, "clipster", now=NOW)
    clipster.sync_clipster(env.conn, env.cfg, force=False, now=NOW)
    assert ("profile",) not in events and not api.calls and db.kv_get(env.conn, KEY) is None, f"SF2: respect {obstacle}"
    if obstacle == "pause":
        pause.unlink()
    elif obstacle == "stop":
        env.conn.execute("DELETE FROM account_events WHERE account_id=?", (MARKET,))
        env.conn.commit()
    elif obstacle == "login":
        session_keepalive.clear_needs_login_backoff(env.conn, "clipster")
    events, api = wire(monkeypatch, env)
    clipster.sync_clipster(env.conn, env.cfg, force=False, now=NOW + timedelta(seconds=1))
    assert ("profile",) in events and api.calls and db.kv_get(env.conn, KEY) is not None, "SF2: sync resumes"


@pytest.mark.parametrize("failure", ["status", "contentrewards", "clipster"])
def test_sf2_loop_pass_source_failures_are_isolated(world, monkeypatch, failure):
    env = world.env
    clock = FakeClock(NOW)
    clock.install(monkeypatch)
    called = []
    actual_sync = clipster.sync_clipster
    events, api = wire(monkeypatch, env)

    def boundary(name, result, delegate=None):
        def call(*args, **kwargs):
            called.append((name, kwargs.get("force")))
            if name == failure:
                raise RuntimeError(f"temporary {name} failure")
            return delegate(*args, **kwargs) if delegate else result
        return call

    monkeypatch.setattr(submit, "refresh_status", boundary("status", 0))
    monkeypatch.setattr(submit, "sync_contentrewards", boundary("contentrewards", {"ok": True}))
    monkeypatch.setattr(cr, "sync_contentrewards", submit.sync_contentrewards)
    monkeypatch.setattr(clipster, "sync_clipster", boundary("clipster", None, actual_sync))
    monkeypatch.setattr(vyro, "sync_vyro", boundary("vyro", {"ok": True}))
    monkeypatch.setattr(track, "run", REAL_TRACK)
    run_loop_once(env)
    assert called == [("status", None), ("contentrewards", False), ("clipster", False)], "SF2: independent loop syncs"
    assert (("profile",) in events) == bool(api.calls) == (failure != "clipster")
    status = world.tick(now=NOW)
    assert status["sync"]["vyro"]["enabled"] is False, "SF2: remote Vyro sync disabled"
    assert "terms" in status["sync"]["vyro"]["reason"].lower()
    lines = remote.format_status(status, now=NOW).lower().splitlines()
    assert any(
        "vyro" in line and "terms" in line and any(word in line for word in ("disabled", "off", "false"))
        for line in lines
    ), "SF2: explain in text"
