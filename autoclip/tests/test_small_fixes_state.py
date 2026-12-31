"""Tests for persisted results and paths across operator actions."""

import json
from datetime import timedelta
from pathlib import Path
from uuid import UUID

from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import appbridge, cli, db, janitor, signin
from conftest import MIDDAY, iso, make_campaign

PROPERTY = settings(
    max_examples=12, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture],
    database=None,
)


def check_CV8(env, name, dry_run):
    try:
        env.cfg.publikclip_home = env.home / "publikclip"
        env.cfg.ensure_dirs()
        missing = env.cfg.sources_dir / f"{name}-gone.mp4"
        directory = env.cfg.sources_dir / f"{name}-directory.mp4"
        outside = env.home / f"{name}-outside.mp4"
        directory.mkdir()
        (directory / "keep.txt").write_text("keep", encoding="utf-8")
        outside.write_bytes(b"keep")
        outside_missing = env.home / f"{name}-outside-missing.mp4"
        campaign = make_campaign(status="done")
        env.seed.campaign(campaign)
        env.conn.execute("UPDATE campaigns SET status='done' WHERE id=?", (campaign.id,))
        for ix, path in enumerate((missing, directory, outside, outside_missing)):
            sha = f"{ix:064x}"
            env.conn.execute(
                "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES(?,?,?,?)",
                (sha, campaign.id, str(path), iso(MIDDAY)),
            )
        env.conn.commit()
        spent_work = env.cfg.clip_jobs_dir / ("0" * 16)
        spent_work.mkdir(parents=True)
        (spent_work / "done.txt").write_bytes(b"spent")

        report = janitor.sweep(env.conn, env.cfg, now=MIDDAY, dry_run=dry_run)
        errors = report["errors"]
        assert not any(str(missing) in error for error in errors), errors
        assert any(str(directory) in error and "not a file" in error for error in errors), errors
        assert any(str(outside) in error and "outside" in error for error in errors), errors
        assert any(str(outside_missing) in error and "outside" in error for error in errors), errors
        assert str(spent_work) in report["deleted"], report
        assert spent_work.exists() is dry_run
        assert (directory / "keep.txt").read_text(encoding="utf-8") == "keep"
        assert outside.read_bytes() == b"keep"
    finally:
        env.conn.close()


@seed(406)
@PROPERTY
@given(st.integers(0, 10**8), st.booleans())
def test_CV8_property_spent_source_paths(make_env, tmp_path_factory, suffix, dry_run):
    home = tmp_path_factory.mktemp("cv8")
    check_CV8(make_env(home_name=home), f"footage-{suffix}", dry_run)


def test_CV8_missing_spent_source_still_releases_work_dir(make_env):
    check_CV8(make_env(), "episode", False)


def check_OB10(tmp_path, monkeypatch, capsys, session_id, status, detail):
    home = tmp_path / str(session_id)
    sessions = home / "signin_sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    sid = session_id.hex
    path = sessions / f"{sid}.json"
    result = {
        "session_id": sid, "status": status, "platform": "instagram", "worker_pid": 4321,
        "detail": detail, "updated_at": iso(MIDDAY),
    }
    if status == "connected":
        result["account"] = {"id": "ig_test", "handle": "local_test"}
    else:
        result.update(code="offline", error=detail)
    path.write_text(json.dumps(result), encoding="utf-8")
    original = path.read_bytes()
    process_actions = []

    def process_action(*args):
        process_actions.append(args)
        return None

    with monkeypatch.context() as patch:
        patch.setattr(signin.remote, "list_processes", process_action)
        patch.setattr(signin.winprocess, "snapshot", process_action)
        patch.setattr(signin.remote, "kill_tree", process_action)
        patch.setattr(signin.os, "killpg", process_action, raising=False)
        for _ in range(2):
            assert cli.main(["--home", str(home), "app", "account-signin-cancel", "--session", sid]) == 0
            assert json.loads(capsys.readouterr().out) == {"ok": True, "cancelled": False}
            assert path.read_bytes() == original
            assert sorted(p.name for p in sessions.iterdir()) == [path.name]
        assert not process_actions


@seed(410)
@PROPERTY
@given(st.uuids(), st.sampled_from(("connected", "error")), st.text(min_size=1, max_size=40))
def test_OB10_property_terminal_signin_results_survive_cancel(tmp_path, monkeypatch, capsys, sid, status, detail):
    check_OB10(tmp_path, monkeypatch, capsys, sid, status, detail)


def test_OB10_offline_signin_failure_survives_cancel(tmp_path, monkeypatch, capsys):
    check_OB10(tmp_path, monkeypatch, capsys, UUID(int=21), "error", "The login page is offline.")


def check_AB4a(make_env, stamp, suffix):
    env = make_env(home_name=f"ab4a-{suffix}")
    try:
        acct = next(acct for acct in env.cfg.accounts if acct.id == "ig1")
        profile = Path(acct.profile_dir)
        profile.mkdir(parents=True, exist_ok=True)
        db.kv_set(env.conn, "appbridge:acct_check:ig1", json.dumps({
            "state": "connected", "handle_seen": acct.handle, "checked_at": stamp,
        }))

        def status():
            view = appbridge.verb_status(env.cfg, now=MIDDAY, procs=lambda: [])
            assert view["ok"]
            entry = next(item for item in view["accounts"] if item["id"] == "ig1")
            return entry["state"], entry["last_checked_at"]

        assert status() == ("connected", stamp)
        profile.rmdir()
        assert status() == ("sign_in_again", stamp)
    finally:
        env.conn.close()


@seed(404)
@PROPERTY
@given(st.integers(0, 59))
def test_AB4a_property_connected_check_survives_profile_loss(make_env, minute):
    checked_at = MIDDAY.replace(minute=minute) - timedelta(hours=1)
    check_AB4a(make_env, iso(checked_at), minute)


def test_AB4a_missing_profile_preserves_last_check(make_env):
    check_AB4a(make_env, "2026-12-01T11:55:00+00:00", "example")
