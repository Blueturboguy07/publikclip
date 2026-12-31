"""Marketplace connections (RESEARCH.md 9.1; AC-14, HC-5, HC-6, E30, E36).

A connection is a persistent Chrome profile the owner signs in to by hand. These tests use a fake browser whose pages change
over virtual time (researchkit.FakeOpener), so a sign-in that "happens at second 30" needs no real wait and no real browser.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from researchkit import renv, renv_factory  # noqa: F401  (pytest fixtures defined in researchkit)
from researchkit import (CAPTCHA_FRAME, CAPTCHA_URL, LOGGED_IN, LOGIN_HEADING, LOGIN_LINK, NOW, PLAIN_PAGE, FakeOpener, hours,
                         iso)

MARKETPLACES = ("contentrewards", "vyro", "clipster", "clipping", "tryshoot")
STATUSES = {"not_connected", "needs_login", "connected", "unverified", "busy"}
PLANTED = "Welcome back, Dana Whitfield (dana.whitfield@example.com)"
PAGE_WITH_PERSONAL_TEXT = {"url": "https://www.contentrewards.com/home", "present": (), "title": PLANTED,
                           "texts": {"h1": [PLANTED], "h2": ["dana.whitfield@example.com"]}}


@pytest.fixture
def env(renv_factory):
    return renv_factory()


def stored(env, marketplace="contentrewards"):
    rows = env.rows("SELECT * FROM marketplace_connections WHERE marketplace=?", (marketplace,))
    return rows[0] if rows else None


def opener(env, timeline, **kw):
    return FakeOpener(env.vt, timeline, **kw)


def seed_connection(env, marketplace="contentrewards", status="connected", detail=""):
    from autoclip import connections

    pdir = connections.profile_dir_for(env.cfg, marketplace)
    env.conn.execute("INSERT OR REPLACE INTO marketplace_connections(marketplace,profile_dir,status,detail,last_checked_at,"
                     "last_connected_at,created_at) VALUES (?,?,?,?,?,?,?)",
                     (marketplace, str(pdir), status, detail, iso(NOW - hours(30)),
                      iso(NOW - hours(30)) if status == "connected" else None, iso(NOW - hours(100))))
    env.conn.commit()


def guarded_tables(env):
    snap = dict(env.protected())
    for t in ("research_suggestions", "research_cache", "research_snapshots", "research_runs", "source_origin"):
        snap[t] = [tuple(r) for r in env.conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall()]
    snap["kv"] = [tuple(r) for r in env.conn.execute("SELECT * FROM kv ORDER BY key").fetchall()]
    return snap


def refused(call, env, op):
    """E30: a refusal is either a returned Connection whose detail says paused or an exception that says so."""
    try:
        out = call()
    except Exception as e:  # noqa: BLE001
        assert "paused" in str(e).lower(), f"{op} refused for another reason: {e!r}"
        return None
    assert out.detail == "paused", f"{op} must refuse with the detail 'paused', got {out.detail!r}"
    return out


# ---------------------------------------------------------------------------------------------------------------
# profile directories and the list
# ---------------------------------------------------------------------------------------------------------------
def test_marketplaces_constant():
    from autoclip import connections

    assert tuple(connections.MARKETPLACES) == MARKETPLACES


def test_profile_dirs_follow_the_documented_names(env):
    from autoclip import connections

    assert Path(connections.profile_dir_for(env.cfg, "contentrewards")) == env.home / "profiles" / "marketplace_contentrewards"
    assert Path(connections.profile_dir_for(env.cfg, "vyro")) == env.home / "profiles" / "marketplace_vyro"
    assert Path(connections.profile_dir_for(env.cfg, "clipster")) == env.home / "profiles" / "marketplace_clipster"


def test_the_content_rewards_profile_is_the_one_the_submitter_uses_when_the_setting_exists(renv_factory, tmp_path):
    from autoclip import connections

    chosen = tmp_path / "elsewhere" / "cr_profile"
    env = renv_factory(settings={"marketplace_profile_dir": str(chosen)})
    assert Path(connections.profile_dir_for(env.cfg, "contentrewards")) == chosen
    assert Path(connections.profile_dir_for(env.cfg, "vyro")) == env.home / "profiles" / "marketplace_vyro", "only contentrewards reuses it"


def test_an_unknown_marketplace_is_refused(env):
    from autoclip import connections

    with pytest.raises(Exception):  # noqa: B017  (the exception type is not part of the contract)
        connections.check(env.conn, env.cfg, "onlyfans", opener=opener(env, LOGGED_IN))


def test_list_connections_always_has_one_entry_per_marketplace_in_order(env):
    from autoclip import connections

    got = connections.list_connections(env.conn, env.cfg)
    assert [c.marketplace for c in got] == list(MARKETPLACES)
    assert all(c.status == "not_connected" for c in got)
    assert all(Path(c.profile_dir) == connections.profile_dir_for(env.cfg, c.marketplace) for c in got)


def test_list_connections_shows_stored_rows_and_fills_the_rest(env):
    from autoclip import connections

    seed_connection(env, "vyro", "unverified")
    got = {c.marketplace: c for c in connections.list_connections(env.conn, env.cfg)}
    assert got["vyro"].status == "unverified" and got["vyro"].last_checked_at is not None
    assert got["contentrewards"].status == "not_connected" and got["clipster"].status == "not_connected"


# ---------------------------------------------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------------------------------------------
def test_check_content_rewards_connected_when_there_is_no_login_link_and_no_block(env):
    from autoclip import connections

    op = opener(env, LOGGED_IN)
    c = connections.check(env.conn, env.cfg, "contentrewards", opener=op)
    assert c.status == "connected" and c.last_connected_at is not None and c.last_checked_at is not None
    row = stored(env)
    assert row["status"] == "connected" and row["last_connected_at"] and row["last_checked_at"]
    assert Path(row["profile_dir"]) == connections.profile_dir_for(env.cfg, "contentrewards")
    assert len(op.calls) == 1 and Path(op.calls[0]["profile_dir"]) == connections.profile_dir_for(env.cfg, "contentrewards")
    assert op.calls[0]["kwargs"].get("headless") is True, "a check never shows a window"
    assert op.pages[0].visited, "it loads the marketplace home"


@pytest.mark.parametrize("state", [LOGIN_LINK, LOGIN_HEADING], ids=["login_link", "login_heading"])
def test_check_content_rewards_needs_login_when_a_login_marker_is_seen(env, state):
    from autoclip import connections

    seed_connection(env, "contentrewards", "connected")
    c = connections.check(env.conn, env.cfg, "contentrewards", opener=opener(env, state))
    assert c.status == "needs_login"
    assert stored(env)["status"] == "needs_login"
    assert stored(env)["last_connected_at"] == iso(NOW - hours(30)), "the last time it was connected stays on record"


@pytest.mark.parametrize("marketplace", ["vyro", "clipster"])
def test_check_without_a_known_marker_is_unverified_never_connected(env, marketplace):
    from autoclip import connections

    c = connections.check(env.conn, env.cfg, marketplace, opener=opener(env, PLAIN_PAGE))
    assert c.status == "unverified"
    assert stored(env, marketplace)["status"] == "unverified"


@pytest.mark.parametrize("state", [CAPTCHA_FRAME, CAPTCHA_URL], ids=["captcha_iframe", "captcha_url"])
def test_check_on_a_challenge_page_leaves_the_status_alone_and_says_so(env, state):
    from autoclip import connections

    seed_connection(env, "contentrewards", "connected")
    before_events = env.rows("SELECT COUNT(*) AS n FROM account_events")[0]["n"]
    c = connections.check(env.conn, env.cfg, "contentrewards", opener=opener(env, state))
    assert c.status == "connected" and c.detail == "challenge_seen"
    assert stored(env)["status"] == "connected" and stored(env)["detail"] == "challenge_seen"
    assert env.rows("SELECT COUNT(*) AS n FROM account_events")[0]["n"] == before_events


def test_ac14_check_and_connect_write_only_the_connection_table_even_on_login_and_captcha_pages(env):
    from autoclip import connections

    env.seed_activity()
    before = guarded_tables(env)
    for state in (LOGIN_LINK, LOGIN_HEADING, CAPTCHA_FRAME, CAPTCHA_URL, LOGGED_IN):
        connections.check(env.conn, env.cfg, "contentrewards", opener=opener(env, state))
    connections.connect(env.conn, env.cfg, "contentrewards", timeout_s=30.0, opener=opener(env, [(0.0, LOGIN_LINK), (6.0, CAPTCHA_FRAME)]))
    assert guarded_tables(env) == before
    assert env.rows("SELECT COUNT(*) AS n FROM account_events WHERE account_id LIKE 'marketplace%'")[0]["n"] == 0


def test_ac14_the_stored_detail_is_short_and_never_page_text(env):
    from autoclip import connections

    for state in (PAGE_WITH_PERSONAL_TEXT, LOGIN_LINK, CAPTCHA_FRAME, LOGGED_IN):
        connections.check(env.conn, env.cfg, "contentrewards", opener=opener(env, state))
        row = stored(env)
        assert len(row["detail"]) <= 200 and row["status"] in STATUSES
        blob = " ".join(str(v) for v in row.values()).lower()
        assert "dana" not in blob and "whitfield" not in blob and "example.com" not in blob


def test_ac14_the_database_and_the_logs_never_hold_what_the_page_showed(env):
    from autoclip import connections

    connections.check(env.conn, env.cfg, "contentrewards", opener=opener(env, PAGE_WITH_PERSONAL_TEXT))
    env.conn.commit()
    for p in env.home.rglob("*"):
        if p.is_file() and "profiles" not in p.parts:
            assert b"whitfield" not in p.read_bytes().lower(), p.name


def test_hc6_a_check_never_types_clicks_or_submits(env):
    from autoclip import connections

    op = opener(env, LOGIN_LINK)
    connections.check(env.conn, env.cfg, "contentrewards", opener=op)
    connections.check(env.conn, env.cfg, "contentrewards", opener=opener(env, LOGIN_HEADING))
    assert op.interactions == []


def test_a_check_on_a_busy_profile_gives_busy_and_does_not_touch_the_last_connected_time(env):
    from autoclip import connections

    seed_connection(env, "contentrewards", "connected")
    c = connections.check(env.conn, env.cfg, "contentrewards", opener=opener(env, LOGGED_IN, busy=True))
    assert c.status == "busy"
    assert stored(env)["last_connected_at"] == iso(NOW - hours(30))
    assert env.rows("SELECT COUNT(*) AS n FROM account_events")[0]["n"] == 0


def test_e30_a_check_under_the_pause_file_opens_nothing(env):
    from autoclip import connections

    seed_connection(env, "contentrewards", "connected")
    (env.home / "PAUSE").write_text("paused by the owner")
    op = opener(env, LOGGED_IN)
    refused(lambda: connections.check(env.conn, env.cfg, "contentrewards", opener=op), env, "check")
    assert op.calls == []
    assert stored(env)["status"] == "connected"


# ---------------------------------------------------------------------------------------------------------------
# connect
# ---------------------------------------------------------------------------------------------------------------
def test_connect_opens_headed_and_returns_connected_when_the_owner_signs_in(env):
    from autoclip import connections

    op = opener(env, [(0.0, LOGIN_LINK), (30.0, LOGGED_IN)])
    c = connections.connect(env.conn, env.cfg, "contentrewards", timeout_s=600.0, opener=op)
    assert c.status == "connected" and stored(env)["status"] == "connected" and stored(env)["last_connected_at"]
    assert op.calls[0]["kwargs"].get("headless", False) is False, "the owner needs a visible window"
    assert 27.0 <= env.vt.t - op.pages[0].t0 <= 40.0, "it noticed the sign-in at the next 3 second poll, not later"
    assert any(abs(s - 3.0) < 1e-6 for s in env.vt.sleeps), "it polls every 3 seconds"
    assert op.interactions == [], "the owner types the password, autoclip never does"


def test_connect_that_is_already_signed_in_returns_at_once(env):
    from autoclip import connections

    op = opener(env, LOGGED_IN)
    c = connections.connect(env.conn, env.cfg, "contentrewards", timeout_s=600.0, opener=op)
    assert c.status == "connected"
    assert env.vt.t - op.pages[0].t0 < 10.0


def test_connect_gives_needs_login_when_the_timeout_passes(env):
    from autoclip import connections

    op = opener(env, LOGIN_LINK)
    c = connections.connect(env.conn, env.cfg, "contentrewards", timeout_s=60.0, opener=op)
    assert c.status == "needs_login" and stored(env)["status"] == "needs_login"
    spent = env.vt.t - op.pages[0].t0
    assert 57.0 <= spent <= 70.0, f"it waited out the timeout on virtual time, not longer (spent {spent})"
    assert stored(env)["last_connected_at"] is None


def test_connect_when_the_window_closes_on_a_marketplace_without_a_marker_is_unverified(env):
    from autoclip import connections

    op = opener(env, PLAIN_PAGE, closed_at=20.0)
    c = connections.connect(env.conn, env.cfg, "vyro", timeout_s=600.0, opener=op)
    assert c.status == "unverified" and stored(env, "vyro")["status"] == "unverified"
    assert env.vt.t - op.pages[0].t0 < 40.0, "a closed window ends the wait"


def test_connect_when_the_window_closes_before_any_sign_in_is_never_connected(env):
    from autoclip import connections

    op = opener(env, LOGIN_LINK, closed_at=20.0)
    c = connections.connect(env.conn, env.cfg, "contentrewards", timeout_s=600.0, opener=op)
    assert c.status in ("unverified", "needs_login")
    assert env.vt.t - op.pages[0].t0 < 40.0


def test_e36_connect_on_a_profile_the_loop_holds_returns_busy(env):
    from autoclip import connections

    c = connections.connect(env.conn, env.cfg, "contentrewards", timeout_s=30.0, opener=opener(env, LOGGED_IN, busy=True))
    assert c.status == "busy"
    assert env.rows("SELECT COUNT(*) AS n FROM account_events")[0]["n"] == 0


def test_e30_connect_under_the_pause_file_opens_nothing(env):
    from autoclip import connections

    (env.home / "PAUSE").write_text("paused by the owner")
    op = opener(env, LOGGED_IN)
    refused(lambda: connections.connect(env.conn, env.cfg, "contentrewards", timeout_s=30.0, opener=op), env, "connect")
    assert op.calls == []
    row = stored(env)
    assert row is None or row["status"] != "connected"


# ---------------------------------------------------------------------------------------------------------------
# disconnect
# ---------------------------------------------------------------------------------------------------------------
def make_profile(env, marketplace="contentrewards"):
    from autoclip import connections

    pdir = Path(connections.profile_dir_for(env.cfg, marketplace))
    (pdir / "Default").mkdir(parents=True, exist_ok=True)
    (pdir / "Default" / "Cookies").write_text("sqlite stand in")
    return pdir


def test_disconnect_sets_not_connected_and_keeps_the_profile_folder(env):
    from autoclip import connections

    pdir = make_profile(env)
    seed_connection(env, "contentrewards", "connected")
    c = connections.disconnect(env.conn, env.cfg, "contentrewards")
    assert c.status == "not_connected" and stored(env)["status"] == "not_connected"
    assert pdir.exists() and (pdir / "Default" / "Cookies").exists()


def test_disconnect_purge_deletes_a_profile_under_autoclip_home(env):
    from autoclip import connections

    pdir = make_profile(env)
    seed_connection(env, "contentrewards", "connected")
    c = connections.disconnect(env.conn, env.cfg, "contentrewards", purge=True)
    assert c.status == "not_connected" and not pdir.exists()


def test_disconnect_purge_never_deletes_a_folder_outside_the_profiles_directory(renv_factory, tmp_path):
    from autoclip import connections

    outside = tmp_path / "owners_own_chrome_profile"
    (outside / "Default").mkdir(parents=True)
    (outside / "Default" / "Cookies").write_text("the owner's real browser data")
    env = renv_factory(settings={"marketplace_profile_dir": str(outside)})
    seed_connection(env, "contentrewards", "connected")
    c = connections.disconnect(env.conn, env.cfg, "contentrewards", purge=True)
    assert c.status == "not_connected"
    assert (outside / "Default" / "Cookies").read_text() == "the owner's real browser data"


def test_disconnect_of_a_marketplace_that_was_never_connected_is_harmless(env):
    from autoclip import connections

    c = connections.disconnect(env.conn, env.cfg, "clipster")
    assert c.status == "not_connected"


def test_connection_rows_hold_a_profile_path_a_status_and_timestamps_only(env):
    from autoclip import connections

    connections.check(env.conn, env.cfg, "contentrewards", opener=opener(env, PAGE_WITH_PERSONAL_TEXT))
    cols = {r["name"] for r in env.rows("PRAGMA table_info(marketplace_connections)")}
    assert cols == {"marketplace", "profile_dir", "status", "detail", "last_checked_at", "last_connected_at", "created_at"}
