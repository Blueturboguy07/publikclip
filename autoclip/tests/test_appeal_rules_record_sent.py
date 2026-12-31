"""Independent rule tests for `autoclip appeal record-sent` (AP1, AP29).

Runs the real CLI (`python -m autoclip appeal record-sent ...` and
`python -m autoclip appeal send ...`) plus `appeal.run_stage` and
`appeal.send_appeal` against a real SQLite database in a temporary AUTOCLIP_HOME.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from autoclip import appeal, db
from autoclip.config import load as load_cfg
from autoclip.types import Campaign


@pytest.fixture(autouse=True)
def guards():
    """Allow real CLI subprocesses against temp AUTOCLIP_HOME (no network)."""
    yield


NOW = datetime(2026, 12, 27, 15, 0, 0, tzinfo=timezone.utc)
AUTOCLIP_ROOT = Path(__file__).resolve().parents[1]


def _setup_home(tmp_path: Path, *, mode: str = "auto") -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    prof = home / "profiles" / "yt_rs"
    prof.mkdir(parents=True, exist_ok=True)
    cr_prof = home / "profiles" / "marketplace_contentrewards"
    cr_prof.mkdir(parents=True, exist_ok=True)
    cfg_data = {
        "accounts": [
            {
                "id": "yt_rs",
                "platform": "youtube",
                "handle": "@ytrs",
                "profile_dir": str(prof),
                "niche": "gaming",
                "active": True,
            }
        ],
        "settings": {
            "appeals": {"mode": mode, "max_per_day": 5, "record_video": False},
            "marketplace_profile_dir": str(cr_prof),
        },
    }
    (home / "accounts.yaml").write_text(yaml.safe_dump(cfg_data, sort_keys=False), encoding="utf-8")
    return home


def _run_cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["AUTOCLIP_HOME"] = str(home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    src_path = str(AUTOCLIP_ROOT / "src")
    prev_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{prev_pp}" if prev_pp else src_path
    return subprocess.run(
        [sys.executable, "-m", "autoclip", *args],
        cwd=str(AUTOCLIP_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _seed_ready_appeal(
    conn: sqlite3.Connection,
    home: Path,
    *,
    sub_id: str = "sub_rs1",
    cr_sub_id: str = "c1d2e3f4-1111-2222-3333-444455556666",
    case_id: str | None = None,
    state: str = "needs_review",
) -> Path:
    cfg = load_cfg(home)
    camp = Campaign(
        id="camp_rs1",
        source="contentrewards",
        url="https://contentrewards.com/c/camp_rs1",
        title="Foltyn Clipping",
        brief_text="Post gameplay highlights.",
        score_factors={"inputs": {"org_verified": False}},
        status="joined",
        platforms=["youtube"],
    )
    db.upsert_campaign(conn, camp)
    clip_id = f"clip_{sub_id}"
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        (clip_id, "camp_rs1", f"{clip_id}.mp4", json.dumps({"caption": "Clutch #ad", "title": "Clutch"}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            clip_id,
            "yt_rs",
            "youtube",
            f"idem-{sub_id}",
            f"https://www.youtube.com/shorts/RsVid{sub_id[-4:]}",
            "published",
            (NOW - timedelta(days=5)).isoformat(),
        ),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, "
        "rejection_note, cr_reviewed_at, cr_views, cr_likes, cr_comments) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            cr_sub_id,
            post_id,
            "camp_rs1",
            "submitted",
            "rejected",
            "Low engagement / suspected botted views",
            (NOW - timedelta(days=2)).isoformat(),
            29400,
            82,
            5,
        ),
    )
    ev_dir = cfg.appeals_dir / sub_id
    ev_dir.mkdir(parents=True, exist_ok=True)
    pdf = ev_dir / "studio_all_clips.pdf"
    pdf.write_bytes(b"%PDF-1.4\n1 0 obj <<>> endobj\ntrailer <<>>\n%%EOF\n")
    files = [{"kind": "studio_pdf", "path": str(pdf), "bytes": pdf.stat().st_size}]
    ev_payload = {
        "evidence": {
            "submission": {
                "category": "engagement",
                "rejection_note": "Low engagement / suspected botted views",
                "platform": "youtube",
                "campaign_title": "Foltyn Clipping",
            },
            "public_metrics": {"views": 29400, "likes": 82, "comments": 5},
            "studio_analytics": {
                "views": 29400,
                "engaged_views": 14700,
                "stayed_to_watch_pct": 74.3,
                "avg_view_duration_s": 22,
                "watch_time_hours": 142.5,
                "traffic_sources": {
                    "shorts_feed": 94.2,
                    "external": 0.8,
                    "direct_or_unknown": 0.4,
                },
                "organic_share_pct": 94.2,
                "external_plus_direct_pct": 1.2,
            },
            "rules": {"campaign_page_text": "Post gameplay highlights.", "linked_doc_text": ""},
            "clip": {"caption": "Clutch #ad", "title": "Clutch", "hashtags": ["#ad"], "paid_label": False},
        }
    }
    (ev_dir / "evidence.json").write_text(json.dumps(ev_payload), encoding="utf-8")
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, cr_submission_id, post_id, campaign_id, account_id, platform, clip_title, "
        "rejection_note, category, rejected_at, deadline_at, org_verified, case_id, state, verdict, "
        "draft, evidence_dir, files_json, organic_proven, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            cr_sub_id,
            post_id,
            "camp_rs1",
            "yt_rs",
            "youtube",
            "Clutch",
            "Low engagement / suspected botted views",
            "engagement",
            (NOW - timedelta(days=2)).isoformat(),
            (NOW + timedelta(days=28)).isoformat(),
            0,
            case_id,
            state,
            "strong",
            "Views are 29,400 with 94.2% Shorts feed traffic in YouTube Studio.",
            str(ev_dir),
            json.dumps(files),
            1,
            NOW.isoformat(),
            NOW.isoformat(),
        ),
    )
    conn.commit()
    return ev_dir


def _seed_prior_sent(conn: sqlite3.Connection, *, sent_at: datetime, sub_id: str = "sub_prior_rs") -> None:
    ts = sent_at.isoformat()
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, campaign_id, account_id, platform, category, state, verdict, "
        "organic_proven, sent_at, send_attempted_at, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (sub_id, "camp_prior", "yt_rs", "youtube", "engagement", "sent", "strong", 1, ts, ts, ts, ts),
    )
    conn.commit()


def _appeal_row(conn: sqlite3.Connection, sub_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone()
    assert row is not None
    return dict(row)


def test_record_sent_refuses_unknown_submission_and_leaves_db_untouched(tmp_path: Path) -> None:
    home = _setup_home(tmp_path)
    cfg = load_cfg(home)
    conn = db.connect(cfg)
    try:
        before_count = conn.execute("SELECT COUNT(*) FROM appeals").fetchone()[0]
    finally:
        conn.close()

    proc = _run_cli(
        home,
        "appeal",
        "record-sent",
        "sub_does_not_exist_999",
        "--at",
        "2026-12-27T11:30:00+00:00",
        "--case",
        "case9999",
        "--json",
    )
    assert proc.returncode != 0, f"Expected non-zero exit for unknown submission, got stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload.get("ok") is False

    conn = db.connect(cfg)
    try:
        after_count = conn.execute("SELECT COUNT(*) FROM appeals").fetchone()[0]
        assert after_count == before_count == 0
    finally:
        conn.close()


@pytest.mark.parametrize(
    "bad_time",
    [
        "not-a-timestamp",
        "2026-99-99T25:00:00Z",
        "",
        "yesterday",
        "12/27/2026",
    ],
)
def test_record_sent_refuses_bad_time_and_never_substitutes_now(tmp_path: Path, bad_time: str) -> None:
    home = _setup_home(tmp_path)
    cfg = load_cfg(home)
    conn = db.connect(cfg)
    try:
        _seed_ready_appeal(conn, home, sub_id="sub_badtime", case_id=None, state="needs_review")
        before = _appeal_row(conn, "sub_badtime")
    finally:
        conn.close()

    proc = _run_cli(
        home,
        "appeal",
        "record-sent",
        "sub_badtime",
        "--at",
        bad_time,
        "--case",
        "deadbeef",
        "--json",
    )
    assert proc.returncode != 0, f"Expected refusal for bad --at={bad_time!r}, got rc=0 stdout={proc.stdout!r}"
    if proc.stdout.strip():
        payload = json.loads(proc.stdout)
        assert payload.get("ok") is False

    conn = db.connect(cfg)
    try:
        after = _appeal_row(conn, "sub_badtime")
        assert after == before, f"Bad --at={bad_time!r} mutated DB row: before={before} after={after}"
        assert after["state"] == "needs_review"
        assert after["sent_at"] is None
        assert after["send_attempted_at"] is None
        assert after["case_id"] is None
    finally:
        conn.close()


def test_record_sent_repeat_same_case_id_keeps_row_untouched(tmp_path: Path) -> None:
    home = _setup_home(tmp_path)
    cfg = load_cfg(home)
    conn = db.connect(cfg)
    try:
        _seed_ready_appeal(conn, home, sub_id="sub_rep", case_id=None, state="needs_review")
    finally:
        conn.close()

    first_at = "2026-12-27T10:15:00+00:00"
    p1 = _run_cli(
        home,
        "appeal",
        "record-sent",
        "sub_rep",
        "--at",
        first_at,
        "--case",
        "a1b2c3d4",
        "--json",
    )
    assert p1.returncode == 0, f"First record-sent failed: stdout={p1.stdout!r} stderr={p1.stderr!r}"
    j1 = json.loads(p1.stdout)
    assert j1.get("ok") is True

    conn = db.connect(cfg)
    try:
        snap1 = _appeal_row(conn, "sub_rep")
    finally:
        conn.close()
    assert snap1["state"] == "sent"
    assert snap1["case_id"] == "a1b2c3d4"
    assert snap1["sent_at"] is not None
    assert datetime.fromisoformat(snap1["sent_at"]) == datetime.fromisoformat(first_at)
    assert snap1["send_attempted_at"] is not None

    # Repeat with same case_id (even with a different --at timestamp): succeeds and changes NOTHING
    p2 = _run_cli(
        home,
        "appeal",
        "record-sent",
        "sub_rep",
        "--at",
        "2026-12-27T14:45:00+00:00",
        "--case",
        "a1b2c3d4",
        "--json",
    )
    assert p2.returncode == 0, f"Idempotent repeat failed: stdout={p2.stdout!r} stderr={p2.stderr!r}"
    j2 = json.loads(p2.stdout)
    assert j2.get("ok") is True

    conn = db.connect(cfg)
    try:
        snap2 = _appeal_row(conn, "sub_rep")
    finally:
        conn.close()
    assert snap2 == snap1, f"Repeat record-sent altered stored row: before={snap1} after={snap2}"


def test_record_sent_repeat_with_different_case_id_is_refused(tmp_path: Path) -> None:
    home = _setup_home(tmp_path)
    cfg = load_cfg(home)
    conn = db.connect(cfg)
    try:
        _seed_ready_appeal(conn, home, sub_id="sub_diffcase", case_id=None, state="needs_review")
    finally:
        conn.close()

    first_at = "2026-12-27T10:15:00+00:00"
    p1 = _run_cli(
        home,
        "appeal",
        "record-sent",
        "sub_diffcase",
        "--at",
        first_at,
        "--case",
        "a1b2c3d4",
        "--json",
    )
    assert p1.returncode == 0, f"First record-sent failed: stdout={p1.stdout!r} stderr={p1.stderr!r}"

    conn = db.connect(cfg)
    try:
        snap1 = _appeal_row(conn, "sub_diffcase")
    finally:
        conn.close()

    # AP29: Repeat with a DIFFERENT case_id MUST be refused and leave stored row untouched
    p2 = _run_cli(
        home,
        "appeal",
        "record-sent",
        "sub_diffcase",
        "--at",
        first_at,
        "--case",
        "99887766",
        "--json",
    )
    assert p2.returncode != 0, f"AP29 violated: expected refusal for conflicting --case on repeat, got stdout={p2.stdout!r}"
    j2 = json.loads(p2.stdout)
    assert j2.get("ok") is False

    conn = db.connect(cfg)
    try:
        snap2 = _appeal_row(conn, "sub_diffcase")
    finally:
        conn.close()
    assert snap2 == snap1, f"Conflicting repeat altered stored row: before={snap1} after={snap2}"


def test_record_sent_short_prefix_matches_stored_full_case_id(tmp_path: Path) -> None:
    home = _setup_home(tmp_path)
    cfg = load_cfg(home)
    conn = db.connect(cfg)
    try:
        _seed_ready_appeal(conn, home, sub_id="sub_pfx_1", case_id=None, state="needs_review")
    finally:
        conn.close()

    full_id = "a1b2c3d4-1111-2222-3333-444455556666"
    short_id = "a1b2c3d4"
    first_at = "2026-12-27T10:15:00+00:00"

    p1 = _run_cli(home, "appeal", "record-sent", "sub_pfx_1", "--at", first_at, "--case", full_id, "--json")
    assert p1.returncode == 0, f"First record-sent failed: stdout={p1.stdout!r} stderr={p1.stderr!r}"

    conn = db.connect(cfg)
    try:
        snap1 = _appeal_row(conn, "sub_pfx_1")
    finally:
        conn.close()

    # Short prefix of stored full id is the same case and changes nothing
    p2 = _run_cli(
        home,
        "appeal",
        "record-sent",
        "sub_pfx_1",
        "--at",
        "2026-12-27T12:00:00+00:00",
        "--case",
        short_id,
        "--json",
    )
    assert p2.returncode == 0, f"Short prefix repeat should succeed: stdout={p2.stdout!r} stderr={p2.stderr!r}"
    j2 = json.loads(p2.stdout)
    assert j2.get("ok") is True

    conn = db.connect(cfg)
    try:
        snap2 = _appeal_row(conn, "sub_pfx_1")
    finally:
        conn.close()
    assert snap2 == snap1, f"Short prefix repeat altered row: before={snap1} after={snap2}"


def test_record_sent_full_id_matches_stored_short_prefix_case_id(tmp_path: Path) -> None:
    home = _setup_home(tmp_path)
    cfg = load_cfg(home)
    conn = db.connect(cfg)
    try:
        _seed_ready_appeal(conn, home, sub_id="sub_pfx_2", case_id=None, state="needs_review")
    finally:
        conn.close()

    short_id = "a1b2c3d4"
    full_id = "a1b2c3d4-1111-2222-3333-444455556666"
    first_at = "2026-12-27T10:15:00+00:00"

    p1 = _run_cli(home, "appeal", "record-sent", "sub_pfx_2", "--at", first_at, "--case", short_id, "--json")
    assert p1.returncode == 0, f"First record-sent failed: stdout={p1.stdout!r} stderr={p1.stderr!r}"

    conn = db.connect(cfg)
    try:
        snap1 = _appeal_row(conn, "sub_pfx_2")
    finally:
        conn.close()

    # Full id starting with stored short id is the same case and changes nothing
    p2 = _run_cli(
        home,
        "appeal",
        "record-sent",
        "sub_pfx_2",
        "--at",
        "2026-12-27T12:00:00+00:00",
        "--case",
        full_id,
        "--json",
    )
    assert p2.returncode == 0, f"Full id repeat should succeed: stdout={p2.stdout!r} stderr={p2.stderr!r}"
    j2 = json.loads(p2.stdout)
    assert j2.get("ok") is True

    conn = db.connect(cfg)
    try:
        snap2 = _appeal_row(conn, "sub_pfx_2")
    finally:
        conn.close()
    assert snap2 == snap1, f"Full id repeat altered row: before={snap1} after={snap2}"


@pytest.mark.parametrize(
    "stored_id,repeat_id",
    [
        ("a1b2c3d4-1111-2222-3333-444455556666", "99887766"),
        ("a1b2c3d4-1111-2222-3333-444455556666", "a1b2c3d5"),
        ("a1b2c3d4-1111-2222-3333-444455556666", "1b2c3d4"),
        ("a1b2c3d4-1111-2222-3333-444455556666", "a1b2c3d4-9999-2222-3333-444455556666"),
        ("a1b2c3d4", "b1b2c3d4-1111-2222-3333-444455556666"),
    ],
)
def test_record_sent_non_matching_case_ids_refused_and_change_nothing(
    tmp_path: Path, stored_id: str, repeat_id: str
) -> None:
    home = _setup_home(tmp_path)
    cfg = load_cfg(home)
    conn = db.connect(cfg)
    try:
        _seed_ready_appeal(conn, home, sub_id="sub_pfx_bad", case_id=None, state="needs_review")
    finally:
        conn.close()

    first_at = "2026-12-27T10:15:00+00:00"
    p1 = _run_cli(home, "appeal", "record-sent", "sub_pfx_bad", "--at", first_at, "--case", stored_id, "--json")
    assert p1.returncode == 0

    conn = db.connect(cfg)
    try:
        snap1 = _appeal_row(conn, "sub_pfx_bad")
    finally:
        conn.close()

    p2 = _run_cli(home, "appeal", "record-sent", "sub_pfx_bad", "--at", first_at, "--case", repeat_id, "--json")
    assert p2.returncode != 0, f"Expected refusal for {stored_id!r} vs {repeat_id!r}, got stdout={p2.stdout!r}"
    j2 = json.loads(p2.stdout)
    assert j2.get("ok") is False
    assert j2.get("reason") == "case_conflict"

    conn = db.connect(cfg)
    try:
        snap2 = _appeal_row(conn, "sub_pfx_bad")
    finally:
        conn.close()
    assert snap2 == snap1, f"Conflicting repeat altered row: before={snap1} after={snap2}"



def test_after_record_sent_neither_loop_nor_person_can_send_again(tmp_path: Path) -> None:
    home = _setup_home(tmp_path, mode="auto")
    cfg = load_cfg(home)
    conn = db.connect(cfg)
    try:
        # Prior sent appeal > 24h ago so auto-send would otherwise be 100% eligible
        _seed_prior_sent(conn, sent_at=NOW - timedelta(days=3))
        _seed_ready_appeal(conn, home, sub_id="sub_once", case_id=None, state="needs_review")
        # Sanity check: before record-sent, can_auto_send is True
        ok_before, why_before = appeal.can_auto_send(conn, cfg, _appeal_row(conn, "sub_once"), now=NOW)
        assert ok_before is True, f"Precondition failed: expected eligible before record-sent, got {why_before!r}"
    finally:
        conn.close()

    sent_at = "2026-12-27T11:00:00+00:00"
    rec = _run_cli(
        home,
        "appeal",
        "record-sent",
        "sub_once",
        "--at",
        sent_at,
        "--case",
        "hand7777",
        "--json",
    )
    assert rec.returncode == 0, f"record-sent failed: stdout={rec.stdout!r} stderr={rec.stderr!r}"

    sender_calls: list[dict[str, Any]] = []

    def fail_if_called(ctx, draft_txt, ufiles, before_click):
        sender_calls.append({"sub": ctx.get("submission_id"), "draft": draft_txt})
        raise AssertionError("Sender must NEVER be called for an appeal recorded as sent!")

    conn = db.connect(cfg)
    try:
        snap_sent = _appeal_row(conn, "sub_once")
        assert snap_sent["state"] == "sent"
        assert snap_sent["case_id"] == "hand7777"

        # 1. Loop auto-send check & run_stage must never send it
        ok_after, _why_after = appeal.can_auto_send(conn, cfg, snap_sent, now=NOW)
        assert ok_after is False

        stage_res = appeal.run_stage(
            conn,
            cfg,
            now=NOW,
            sender=fail_if_called,
            outcome_reader=lambda _ctx: {"outcome": "pending", "phase": "Waiting"},
            notifier=lambda *_a, **_k: None,
        )
        assert stage_res["sent"] == 0
        assert sender_calls == []

        # 2. Manual person call via send_appeal (normal AND force=True) must refuse
        man1 = appeal.send_appeal(conn, cfg, "sub_once", now=NOW, sender=fail_if_called)
        assert man1["ok"] is False
        assert sender_calls == []

        man_force = appeal.send_appeal(conn, cfg, "sub_once", now=NOW, sender=fail_if_called, force=True)
        assert man_force["ok"] is False
        assert sender_calls == []

        # Also check lookup by case_id
        man_case = appeal.send_appeal(conn, cfg, "hand7777", now=NOW, sender=fail_if_called, force=True)
        assert man_case["ok"] is False
        assert sender_calls == []
    finally:
        conn.close()

    # 3. Manual person via CLI `autoclip appeal send <id> --force --json` must refuse without opening browser
    cli_send = _run_cli(home, "appeal", "send", "sub_once", "--force", "--json")
    assert cli_send.returncode != 0, f"CLI appeal send --force should refuse sent appeal: {cli_send.stdout!r}"
    j_send = json.loads(cli_send.stdout)
    assert j_send.get("ok") is False

    conn = db.connect(cfg)
    try:
        final_row = _appeal_row(conn, "sub_once")
        assert final_row["state"] == "sent"
        assert final_row["case_id"] == "hand7777"
        assert final_row["sent_at"] == snap_sent["sent_at"]
    finally:
        conn.close()
