"""Independent blind rule tests for AP25 and AP34 crashes, restarts, concurrency, and all 3 send paths.

Drives real subprocesses (SIGKILLed before, at, and after the final press) and
program restarts through all three entry points: loop, command line, and app bridge.
"""
from __future__ import annotations

import json
import os
import random
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from autoclip import appeal, appbridge, cli, db
from autoclip.config import Config, load as load_cfg
from autoclip.types import Campaign
from appeal_site_kit import LocalAppealSite, SupportCase, patch_appeal_browser


@pytest.fixture(autouse=True)
def guards():
    """Real headless Chromium and subprocesses need subprocess and loopback sockets."""
    yield


NOW = datetime(2026, 12, 28, 3, 40, 0, tzinfo=timezone.utc)
AUTOCLIP_ROOT = Path(__file__).resolve().parents[1]


def _worker_env(home: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["AUTOCLIP_HOME"] = str(home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    pp = [str(AUTOCLIP_ROOT / "src"), str(AUTOCLIP_ROOT), str(AUTOCLIP_ROOT / "tests")]
    if env.get("PYTHONPATH"):
        pp.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pp)
    return env


def _setup_home(tmp_path: Path, *, mode: str = "auto") -> Config:
    home = tmp_path / "home"
    data_dir = tmp_path / "data"
    cr_prof = home / "profiles" / "marketplace_contentrewards"
    yt_prof = home / "profiles" / "yt_crash"
    for d in (home, data_dir, cr_prof, yt_prof):
        d.mkdir(parents=True, exist_ok=True)
    yaml_data = {
        "accounts": [
            {
                "id": "yt_crash",
                "platform": "youtube",
                "handle": "@ytcrash",
                "channel_id": "UCcrash1234567890abc",
                "niche": "gaming",
                "active": True,
                "posting": True,
            }
        ],
        "data_dir": str(data_dir),
        "settings": {
            "llm": "gemini",
            "appeals": {"mode": mode, "record_video": False},
            "marketplace_profile_dir": str(cr_prof),
        },
    }
    (home / "accounts.yaml").write_text(yaml.safe_dump(yaml_data, sort_keys=False), encoding="utf-8")
    cfg = load_cfg(home)
    cfg.ensure_dirs()
    return cfg


def _seed_prior_sent(conn: sqlite3.Connection, *, days_ago: int = 5) -> None:
    ts = (NOW - timedelta(days=days_ago)).isoformat()
    conn.execute(
        "INSERT INTO appeals(submission_id, campaign_id, account_id, platform, category, state, verdict, "
        "organic_proven, sent_at, send_attempted_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("sub_prior_c", "camp_prior", "yt_crash", "youtube", "engagement", "sent", "strong", 1, ts, ts, ts, ts),
    )
    conn.commit()


def _seed_ready_appeal(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    sub_id: str = "sub_c1",
    cr_sub_id: str = "c1c2c3d4-1111-2222-3333-444455556666",
    draft: str = "Organic Shorts views at 94.2%. Proof PDF attached.",
) -> list[dict[str, Any]]:
    camp = Campaign(
        id="camp_crash",
        source="contentrewards",
        url="https://contentrewards.com/c/camp_crash",
        title="Foltyn Clipping",
        cpm_by_platform={"youtube": 3.0},
        brief_text="Post gameplay highlights.",
        score_factors={"inputs": {"org_verified": False}},
        status="joined",
        platforms=["youtube"],
    )
    db.upsert_campaign(conn, camp)
    clip_id = f"clip_{sub_id}"
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        (clip_id, "camp_crash", f"{clip_id}.mp4", json.dumps({"caption": "Clutch #ad", "title": "Clutch"}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (clip_id, "yt_crash", "youtube", f"idem-{sub_id}", f"https://www.youtube.com/shorts/Cr{sub_id[-8:]:0<8}", "published", (NOW - timedelta(days=5)).isoformat()),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (sub_id, cr_sub_id, post_id, "camp_crash", "submitted", "rejected", "Suspected botted views", (NOW - timedelta(days=2)).isoformat()),
    )
    ev_dir = cfg.appeals_dir / sub_id
    ev_dir.mkdir(parents=True, exist_ok=True)
    pdf = ev_dir / "studio_proof.pdf"
    pdf.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
    (ev_dir / "evidence.json").write_text(
        json.dumps(
            {
                "evidence": {
                    "submission": {"category": "engagement", "platform": "youtube"},
                    "studio_analytics": {
                        "views": 29400,
                        "engaged_views": 14700,
                        "stayed_to_watch_pct": 74.3,
                        "avg_view_duration_s": 22,
                        "organic_share_pct": 94.2,
                        "external_plus_direct_pct": 1.2,
                        "traffic_sources": {"shorts_feed": 94.2, "external": 0.8},
                    },
                    "clip": {"caption": "Clutch #ad", "title": "Clutch", "hashtags": ["#ad"], "paid_label": False},
                }
            }
        ),
        encoding="utf-8",
    )
    files = [{"kind": "studio_pdf", "path": str(pdf), "size_bytes": pdf.stat().st_size, "mime": "application/pdf"}]
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, cr_submission_id, post_id, campaign_id, account_id, platform, clip_title, "
        "rejection_note, category, rejected_at, deadline_at, org_verified, state, verdict, "
        "reasons_json, draft, draft_revision, evidence_dir, files_json, organic_proven, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            cr_sub_id,
            post_id,
            "camp_crash",
            "yt_crash",
            "youtube",
            "Clutch Highlight",
            "Suspected botted views",
            "engagement",
            (NOW - timedelta(days=2)).isoformat(),
            (NOW + timedelta(days=28)).isoformat(),
            0,
            "ready",
            "strong",
            json.dumps(["Studio shows 94.2% organic traffic."]),
            draft,
            1,
            str(ev_dir),
            json.dumps(files),
            1,
            (NOW - timedelta(days=2)).isoformat(),
            (NOW - timedelta(days=2)).isoformat(),
        ),
    )
    conn.commit()
    return files


def _write_entrypoint_worker(tmp_path: Path) -> Path:
    """Subprocess driver supporting all 3 ways of sending: loop, cli, and app."""
    script = tmp_path / "entry_worker.py"
    script.write_text(
        "import io, json, sys\n"
        "from contextlib import redirect_stdout\n"
        "from datetime import datetime\n"
        "from pathlib import Path\n"
        "from autoclip import appeal, appbridge, cli, db\n"
        "from autoclip.config import load as load_cfg\n"
        "from appeal_site_kit import install_appeal_browser_for_port\n"
        "mode = sys.argv[1]\n"
        "home = Path(sys.argv[2])\n"
        "port = int(sys.argv[3])\n"
        "sub_id = sys.argv[4]\n"
        "now = datetime.fromisoformat(sys.argv[5])\n"
        "out_file = Path(sys.argv[6])\n"
        "prof_override = sys.argv[7] if len(sys.argv) > 7 and sys.argv[7] else ''\n"
        "install_appeal_browser_for_port(port)\n"
        "cfg = load_cfg(home)\n"
        "if prof_override:\n"
        "    cfg.settings['marketplace_profile_dir'] = prof_override\n"
        "if mode == 'loop':\n"
        "    conn = db.connect(cfg)\n"
        "    try:\n"
        "        res = appeal.run_stage(\n"
        "            conn, cfg, now=now,\n"
        "            outcome_reader=lambda *_a, **_k: {'outcome': 'pending'},\n"
        "            notifier=lambda *_a, **_k: None,\n"
        "        )\n"
        "        out_file.write_text(json.dumps(res), encoding='utf-8')\n"
        "    finally:\n"
        "        conn.close()\n"
        "elif mode == 'cli':\n"
        "    buf = io.StringIO()\n"
        "    with redirect_stdout(buf):\n"
        "        rc = cli.main(['appeal', 'send', sub_id, '--json'])\n"
        "    out_file.write_text(json.dumps({'rc': rc, 'stdout': buf.getvalue()}), encoding='utf-8')\n"
        "elif mode == 'app':\n"
        "    res = appbridge.dispatch(cfg, ['appeal-send', '--id', sub_id])\n"
        "    out_file.write_text(json.dumps(res), encoding='utf-8')\n"
        "else:\n"
        "    raise ValueError(mode)\n",
        encoding="utf-8",
    )
    return script


def _wait_flag(flag_path: Path, proc: subprocess.Popen[str], timeout_s: float = 25.0) -> bool:
    end = time.monotonic() + timeout_s
    while not flag_path.exists() and time.monotonic() < end:
        if proc.poll() is not None:
            return False
        time.sleep(0.04)
    return flag_path.exists()


def _kill_sender_hard(proc: subprocess.Popen[str]) -> None:
    """Kill the sender and every program it started (its browser too), with no chance to clean up."""
    if os.name == "nt":
        done = subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=30)
        assert done.returncode == 0, f"could not kill the sender: {done!r}"
    else:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)


# ---------------------------------------------------------------------------
# 1. All 3 ways of sending (loop, cli, app) succeed cleanly on a fresh process
#    and refuse any subsequent send after a restart
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("entry_mode", ["loop", "cli", "app"])
def test_ap25_all_three_send_paths_succeed_once_and_block_after_restart(
    tmp_path: Path, entry_mode: str
) -> None:
    cfg = _setup_home(tmp_path, mode="auto")
    conn = db.connect(cfg)
    _seed_prior_sent(conn, days_ago=4)
    _seed_ready_appeal(conn, cfg, sub_id=f"sub_{entry_mode}", cr_sub_id="e1e2e3e4-1111-2222-3333-444455556666")
    conn.close()

    worker = _write_entrypoint_worker(tmp_path)
    out1 = tmp_path / f"out1_{entry_mode}.json"
    out2 = tmp_path / f"out2_{entry_mode}.json"

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="e1e2e3e4", campaign_title="Foltyn Clipping")]
        site.support_post_submit_mode = "with_date"

        p1 = subprocess.run(
            [sys.executable, str(worker), entry_mode, str(cfg.home), str(site.port), f"sub_{entry_mode}", NOW.isoformat(), str(out1)],
            cwd=str(AUTOCLIP_ROOT),
            env=_worker_env(cfg.home),
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert p1.returncode == 0, f"{entry_mode} failed: stdout={p1.stdout!r} stderr={p1.stderr!r}"
        assert len(site.submissions) == 1

        # Verify DB and app bridge state after first process exited
        conn2 = db.connect(cfg)
        try:
            row = dict(conn2.execute("SELECT * FROM appeals WHERE submission_id=?", (f"sub_{entry_mode}",)).fetchone())
            assert row["state"] == "sent"
            assert row["sent_at"] is not None
            assert row["send_attempted_at"] is not None
        finally:
            conn2.close()

        shown = appbridge.verb_appeal_show(cfg, appeal_id=f"sub_{entry_mode}", now=NOW)
        assert shown["ok"] is True
        assert shown["appeal"]["state"] == "sent"
        assert shown["appeal"]["can_send"] is False
        assert shown["appeal"]["sent_draft"] == "Organic Shorts views at 94.2%. Proof PDF attached."

        # Restart program using the same entry point: must refuse with zero extra submissions
        p2 = subprocess.run(
            [sys.executable, str(worker), entry_mode, str(cfg.home), str(site.port), f"sub_{entry_mode}", (NOW + timedelta(minutes=5)).isoformat(), str(out2)],
            cwd=str(AUTOCLIP_ROOT),
            env=_worker_env(cfg.home),
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert len(site.submissions) == 1, f"Restarted {entry_mode} sent a duplicate appeal!"


# ---------------------------------------------------------------------------
# 2. SIGKILL BEFORE the press: pre-click claim left by dead process CAN be
#    taken over after restart by loop, CLI, or app, and sent exactly once
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("restart_mode", ["loop", "cli", "app"])
def test_ap25_sigkill_before_press_allows_takeover_after_restart(
    tmp_path: Path, restart_mode: str
) -> None:
    cfg = _setup_home(tmp_path, mode="auto")
    conn = db.connect(cfg)
    _seed_prior_sent(conn, days_ago=4)
    _seed_ready_appeal(conn, cfg, sub_id="sub_kill_pre", cr_sub_id="a2b2c2d2-1111-2222-3333-444455556666")
    conn.close()

    worker = _write_entrypoint_worker(tmp_path)
    get_flag = tmp_path / "get_entered.flag"
    get_release = tmp_path / "get_release.flag"
    out_dead = tmp_path / "out_dead.json"
    out_restart = tmp_path / "out_restart.json"

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a2b2c2d2", campaign_title="Foltyn Clipping")]
        site.support_first_get_flag_path = str(get_flag)
        site.support_get_wait_file = str(get_release)

        # Start process 1 in its own process group so SIGKILL kills Chromium too
        p1 = subprocess.Popen(
            [sys.executable, str(worker), "app", str(cfg.home), str(site.port), "sub_kill_pre", NOW.isoformat(), str(out_dead)],
            cwd=str(AUTOCLIP_ROOT),
            env=_worker_env(cfg.home),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            reached = _wait_flag(get_flag, p1, timeout_s=25.0)
            assert reached, f"Worker never reached GET /c/support before exit={p1.poll()}"
            # Kill the sender hard BEFORE click intent (SIGKILL entire process group)
            _kill_sender_hard(p1)
            p1.wait(timeout=10)
        finally:
            get_release.write_text("1", encoding="utf-8")

        # Site received 0 submissions; DB must NOT have sent_at or send_attempted_at
        assert len(site.submissions) == 0
        conn_mid = db.connect(cfg)
        try:
            mid = dict(conn_mid.execute("SELECT * FROM appeals WHERE submission_id='sub_kill_pre'").fetchone())
            assert mid["sent_at"] is None
            assert mid["send_attempted_at"] is None
        finally:
            conn_mid.close()

        # Clear wait gate and restart the program via loop / cli / app
        site.support_first_get_flag_path = None
        site.support_get_wait_file = None
        site.support_post_submit_mode = "with_date"

        p2 = subprocess.run(
            [sys.executable, str(worker), restart_mode, str(cfg.home), str(site.port), "sub_kill_pre", (NOW + timedelta(minutes=2)).isoformat(), str(out_restart)],
            cwd=str(AUTOCLIP_ROOT),
            env=_worker_env(cfg.home),
            capture_output=True,
            text=True,
            timeout=45,
        )
        assert p2.returncode == 0, f"Takeover via {restart_mode} failed: {p2.stdout!r} {p2.stderr!r}"
        assert len(site.submissions) == 1, f"Expected dead pre-click claim to be taken over and sent once via {restart_mode}"

        conn_end = db.connect(cfg)
        try:
            end_row = dict(conn_end.execute("SELECT * FROM appeals WHERE submission_id='sub_kill_pre'").fetchone())
            assert end_row["state"] == "sent"
            assert end_row["sent_at"] is not None
            assert end_row["send_attempted_at"] is not None
        finally:
            conn_end.close()


# ---------------------------------------------------------------------------
# 3. SIGKILL EXACTLY AT THE PRESS and AFTER THE PRESS:
#    dead sender with committed click intent is treated as uncertain on restart,
#    NO sent_at, NO second send via loop, CLI, or app, and outcome follower handles it
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("kill_phase", ["at_press", "after_press"])
def test_ap25_ap34_sigkill_at_or_after_press_treated_as_uncertain_and_blocks_all_three_paths(
    tmp_path: Path, kill_phase: str
) -> None:
    cfg = _setup_home(tmp_path, mode="auto")
    conn = db.connect(cfg)
    _seed_prior_sent(conn, days_ago=4)
    sub_id = f"sub_kill_{kill_phase}"
    cid = "d3e3f3a3" if kill_phase == "at_press" else "d4e4f4a4"
    _seed_ready_appeal(conn, cfg, sub_id=sub_id, cr_sub_id=f"{cid}-1111-2222-3333-444455556666")
    conn.close()

    worker = _write_entrypoint_worker(tmp_path)
    flag = tmp_path / f"{kill_phase}.flag"
    release = tmp_path / f"{kill_phase}_release.flag"
    out_dead = tmp_path / f"dead_{kill_phase}.json"

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id=cid, campaign_title="Foltyn Clipping")]
        if kill_phase == "at_press":
            site.support_post_entered_flag_path = str(flag)
            site.support_post_wait_file = str(release)
        else:
            site.support_post_recorded_flag_path = str(flag)
            site.support_post_after_wait_file = str(release)

        p1 = subprocess.Popen(
            [sys.executable, str(worker), "cli", str(cfg.home), str(site.port), sub_id, NOW.isoformat(), str(out_dead)],
            cwd=str(AUTOCLIP_ROOT),
            env=_worker_env(cfg.home),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            reached = _wait_flag(flag, p1, timeout_s=30.0)
            assert reached, f"Worker never reached {kill_phase} before exit={p1.poll()}"
            # Kill process group hard right at / after press
            _kill_sender_hard(p1)
            p1.wait(timeout=10)
        finally:
            release.write_text("1", encoding="utf-8")

        time.sleep(0.15)
        subs_after_crash = len(site.submissions)
        assert subs_after_crash <= 1
        if kill_phase == "after_press":
            assert subs_after_crash == 1

        # Clear sync hooks before restart checks
        site.support_post_entered_flag_path = None
        site.support_post_wait_file = None
        site.support_post_recorded_flag_path = None
        site.support_post_after_wait_file = None

        # Check what DB holds immediately after crash: intent was committed, NO sent_at
        conn_check = db.connect(cfg)
        try:
            row_mid = dict(conn_check.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
            assert row_mid["sent_at"] is None, f"Dead sender must never have sent_at ({kill_phase})"
            assert row_mid["send_attempted_at"] is not None, f"Click intent must be durable before press ({kill_phase})"
            assert row_mid["state"] in ("sending", "send_uncertain")
        finally:
            conn_check.close()

        # Check what app is told after dead process exited: can_send=False, sent_draft=None
        shown = appbridge.verb_appeal_show(cfg, appeal_id=sub_id, now=NOW + timedelta(minutes=2))
        assert shown["ok"] is True
        assert shown["appeal"]["can_send"] is False
        assert shown["appeal"]["sent_at"] is None
        assert shown["appeal"]["sent_draft"] is None

        # Restart across ALL THREE entry points: loop, cli, app -> NONE may send again!
        for restart_mode in ("loop", "cli", "app"):
            out_r = tmp_path / f"restart_{kill_phase}_{restart_mode}.json"
            pr = subprocess.run(
                [sys.executable, str(worker), restart_mode, str(cfg.home), str(site.port), sub_id, (NOW + timedelta(minutes=5)).isoformat(), str(out_r)],
                cwd=str(AUTOCLIP_ROOT),
                env=_worker_env(cfg.home),
                capture_output=True,
                text=True,
                timeout=35,
            )
            assert len(site.submissions) == subs_after_crash, (
                f"AP25/AP34 VIOLATED: restart via {restart_mode} after {kill_phase} sent another appeal!"
            )

        # After restarts, DB state must be send_uncertain with NO sent_at
        conn_post = db.connect(cfg)
        try:
            row_post = dict(conn_post.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
            assert row_post["state"] == "send_uncertain", (
                f"AP25 requires dead sender with committed intent to be treated as send_uncertain, got {row_post['state']!r}"
            )
            assert row_post["sent_at"] is None
            assert row_post["send_attempted_at"] is not None

            # Outcome follower later resolves send_uncertain when case moves to Done/won without resending
            seen_unc: list[str] = []

            def resolve_unc(arow: dict[str, Any]) -> dict[str, Any]:
                seen_unc.append(arow["submission_id"])
                if arow["submission_id"] == sub_id:
                    return {"outcome": "won", "reason": "Approved"}
                return {"outcome": "pending"}

            appeal.follow_outcomes(conn_post, cfg, now=NOW + timedelta(hours=3), outcome_reader=resolve_unc)
            assert sub_id in seen_unc
            assert len(site.submissions) == subs_after_crash
            final_row = dict(conn_post.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
            assert final_row["state"] == "won"
            assert final_row["outcome"] == "won"
            assert final_row["sent_at"] is None
        finally:
            conn_post.close()


# ---------------------------------------------------------------------------
# 4. Normal pre-click stop releases claim so later send succeeds
# ---------------------------------------------------------------------------
def test_ap25_normal_pre_click_stop_releases_claim_for_clean_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _setup_home(tmp_path, mode="auto")
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn, days_ago=4)
        _seed_ready_appeal(conn, cfg, sub_id="sub_rel", cr_sub_id="f1f2f3f4-1111-2222-3333-444455556666")

        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id="f1f2f3f4", campaign_title="Foltyn Clipping")]
            # First attempt hits sign-in redirect BEFORE click -> normal pre-click stop
            site.support_redirect_login = True

            with patch_appeal_browser(monkeypatch, site):
                r1 = appeal.send_appeal(conn, cfg, "sub_rel", now=NOW)
                assert r1["ok"] is False
                assert len(site.submissions) == 0

                mid = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_rel'").fetchone())
                assert mid["send_attempted_at"] is None
                assert mid["sent_at"] is None
                assert mid["state"] != "sending"

                # Sign-in fixed: retry must succeed cleanly (claim was released!)
                site.support_redirect_login = False
                site.support_post_submit_mode = "with_date"
                r2 = appeal.send_appeal(conn, cfg, "sub_rel", now=NOW + timedelta(minutes=5))
                assert r2["ok"] is True, f"Normal pre-click stop did not release claim: {r2}"
                assert len(site.submissions) == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. Two senders at once (CLI + App) AND concurrent draft edit while claimed
# ---------------------------------------------------------------------------
def test_ap25_ap37_two_senders_at_once_and_concurrent_draft_edit_refused(tmp_path: Path) -> None:
    cfg = _setup_home(tmp_path, mode="auto")
    conn = db.connect(cfg)
    _seed_prior_sent(conn, days_ago=4)
    _seed_ready_appeal(conn, cfg, sub_id="sub_race", cr_sub_id="b1b2b3b4-1111-2222-3333-444455556666")
    conn.close()

    worker = _write_entrypoint_worker(tmp_path)
    prof_a = tmp_path / "prof_race_a"
    prof_b = tmp_path / "prof_race_b"
    prof_a.mkdir()
    prof_b.mkdir()
    get_flag = tmp_path / "race_get.flag"
    get_release = tmp_path / "race_release.flag"
    out_a = tmp_path / "race_a.json"
    out_b = tmp_path / "race_b.json"

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="b1b2b3b4", campaign_title="Foltyn Clipping")]
        site.support_first_get_flag_path = str(get_flag)
        site.support_get_wait_file = str(get_release)
        site.support_post_submit_mode = "with_date"

        p_a = subprocess.Popen(
            [sys.executable, str(worker), "app", str(cfg.home), str(site.port), "sub_race", NOW.isoformat(), str(out_a), str(prof_a)],
            cwd=str(AUTOCLIP_ROOT),
            env=_worker_env(cfg.home),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert _wait_flag(get_flag, p_a, timeout_s=25.0), "Process A never reached Support page"

            # While Process A holds the pre-click send claim:
            # 1) Concurrent appeal-draft-set must refuse with send_in_progress (AP37)
            draft_res = appbridge.dispatch(cfg, ["appeal-draft-set", "--id", "sub_race", "--text", "Edited mid-send"])
            assert draft_res["ok"] is False, f"AP37 violated: draft edit succeeded mid-send: {draft_res}"
            assert draft_res.get("code") == "send_in_progress", f"Expected code=send_in_progress: {draft_res}"
            assert draft_res.get("reason") == "send_in_progress", f"Expected reason=send_in_progress: {draft_res}"
            assert draft_res.get("error") == "This appeal is already being sent.", f"Wrong error message: {draft_res}"

            # 2) Concurrent second sender (CLI / app) must refuse with send_in_progress (AP25/AP37)
            p_b = subprocess.run(
                [sys.executable, str(worker), "app", str(cfg.home), str(site.port), "sub_race", NOW.isoformat(), str(out_b), str(prof_b)],
                cwd=str(AUTOCLIP_ROOT),
                env=_worker_env(cfg.home),
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert p_b.returncode == 0
            res_b = json.loads(out_b.read_text(encoding="utf-8"))
            assert res_b["ok"] is False
            assert res_b.get("reason") == "send_in_progress" or res_b.get("code") == "send_in_progress", (
                f"Expected concurrent sender to get send_in_progress, got {res_b}"
            )
            assert res_b.get("error") == "This appeal is already being sent."

            # Release Process A so it finishes sending
            get_release.write_text("1", encoding="utf-8")
            stdout_a, stderr_a = p_a.communicate(timeout=35)
            assert p_a.returncode == 0, f"Process A failed: {stdout_a!r} {stderr_a!r}"
        finally:
            get_release.write_text("1", encoding="utf-8")
            if p_a.poll() is None:
                p_a.kill()

        res_a = json.loads(out_a.read_text(encoding="utf-8"))
        assert res_a["ok"] is True, f"Process A did not succeed: {res_a}"
        assert len(site.submissions) == 1, f"Two senders submitted {len(site.submissions)} appeals!"


# ---------------------------------------------------------------------------
# 6. Fixed-seed generated-input test for AP25 claim/intent/restart state machine
# ---------------------------------------------------------------------------
def test_ap25_seeded_claim_and_restart_sequences(tmp_path: Path) -> None:
    rng = random.Random(2520261228)
    cfg = _setup_home(tmp_path, mode="auto")
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn, days_ago=10)
        for i in range(6):
            sub_id = f"sub_ap25_{i}"
            _seed_ready_appeal(conn, cfg, sub_id=sub_id, cr_sub_id=f"25{i:06x}-1111-2222-3333-444455556666")
            steps = rng.choice(
                [
                    ["pre_click_fail", "pre_click_fail", "confirm_send", "retry_send"],
                    ["commit_then_crash", "retry_send", "retry_send"],
                    ["confirm_send", "retry_send"],
                ]
            )
            sent_count = 0
            intent_committed = False
            for step_idx, action in enumerate(steps):
                t = NOW + timedelta(days=i + 1, minutes=step_idx * 5)
                if action == "pre_click_fail":
                    res = appeal.send_appeal(
                        conn,
                        cfg,
                        sub_id,
                        now=t,
                        sender=lambda row, draft, files, before_click: {"ok": False, "clicked": False, "reason": "login_required"},
                    )
                    assert res["ok"] is False
                    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
                    assert row["send_attempted_at"] is None
                    assert row["sent_at"] is None
                elif action == "commit_then_crash":
                    def crashing_sender(row, draft, files, before_click):
                        before_click({"case_id": f"25{i:06x}", "attempted_draft": draft})
                        raise RuntimeError("simulated sudden crash at click")

                    res = appeal.send_appeal(conn, cfg, sub_id, now=t, sender=crashing_sender)
                    intent_committed = True
                    assert res["ok"] is False
                    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
                    assert row["state"] == "send_uncertain"
                    assert row["send_attempted_at"] is not None
                    assert row["sent_at"] is None
                elif action == "confirm_send":
                    def ok_sender(row, draft, files, before_click):
                        nonlocal sent_count
                        before_click({"case_id": f"25{i:06x}", "attempted_draft": draft})
                        sent_count += 1
                        return {"ok": True, "clicked": True, "confirmed": True, "case_id": f"25{i:06x}"}

                    res = appeal.send_appeal(conn, cfg, sub_id, now=t, sender=ok_sender)
                    intent_committed = True
                    assert res["ok"] is True
                    assert sent_count == 1
                    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
                    assert row["state"] == "sent"
                    assert row["sent_at"] is not None
                elif action == "retry_send":
                    called = False

                    def forbid_sender(row, draft, files, before_click):
                        nonlocal called
                        called = True
                        before_click({"case_id": f"25{i:06x}"})
                        return {"ok": True, "clicked": True, "confirmed": True}

                    res = appeal.send_appeal(conn, cfg, sub_id, now=t, sender=forbid_sender)
                    assert res["ok"] is False
                    assert intent_committed is True
                    assert called is False, "Retry after committed intent must never invoke sender!"
    finally:
        conn.close()


def test_ap25_lost_page_before_press_releases_claim_and_allows_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _setup_home(tmp_path, mode="auto")
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn, days_ago=4)
        _seed_ready_appeal(conn, cfg, sub_id="sub_lost_pre", cr_sub_id="e5e6e7e8-1111-2222-3333-444455556666")

        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id="e5e6e7e8", campaign_title="Foltyn Clipping")]
            orig_serve = site._serve_cr_get
            drop_once = {"drop": True}

            def drop_page_first(h, path):
                if drop_once["drop"]:
                    drop_once["drop"] = False
                    site._send(h, 500, "<html><body>Connection lost</body></html>")
                    return
                return orig_serve(h, path)

            monkeypatch.setattr(site, "_serve_cr_get", drop_page_first)

            with patch_appeal_browser(monkeypatch, site):
                r1 = appeal.send_appeal(conn, cfg, "sub_lost_pre", now=NOW)
                assert r1["ok"] is False
                assert len(site.submissions) == 0
                mid = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_lost_pre'").fetchone())
                assert mid["send_attempted_at"] is None
                assert mid["sent_at"] is None
                assert mid["state"] != "sending"

                # Retry after page comes back succeeds once
                site.support_post_submit_mode = "with_date"
                r2 = appeal.send_appeal(conn, cfg, "sub_lost_pre", now=NOW + timedelta(minutes=5))
                assert r2["ok"] is True, f"Retry after lost page before press failed: {r2}"
                assert len(site.submissions) == 1
    finally:
        conn.close()
