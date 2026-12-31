"""Subprocess end-to-end tests for the Appeals desktop bridge verbs.

Runs real Python subprocesses (`python -m autoclip app <verb>`) against a
temporary AUTOCLIP_HOME and a real SQLite state.db without stubbing the
functions under test.
"""
from __future__ import annotations

import concurrent.futures
import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from autoclip import appbridge, db
from autoclip.config import load as load_cfg
from abkit import (
    EM_DASH,
    assert_readonly_sqlite_snapshot,
    hold_loop_lock,
    run_bridge,
    snapshot_dir,
)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_accounts_yaml(home: Path, extra_settings: dict[str, Any] | None = None) -> Path:
    data: dict[str, Any] = {
        "accounts": [
            {
                "id": "yt-main",
                "platform": "youtube",
                "handle": "@creator_main",
                "active": True,
                "posting": True,
                "daily_cap": 3,
            }
        ],
        "settings": {
            "llm": "gemini",
        },
    }
    if extra_settings:
        data["settings"].update(extra_settings)
    path = home / "accounts.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _seed_db(home: Path) -> sqlite3.Connection:
    conn = db.connect(load_cfg(home))
    conn.execute(
        "INSERT OR REPLACE INTO campaigns(id, source, url, json, score, status, fetched_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("camp-1", "content_rewards", "https://contentrewards.example/c/1", json.dumps({"id": "camp-1", "source": "content_rewards", "url": "https://contentrewards.example/c/1", "title": "Podcast Clip Rewards"}), 3.5, "open", "2026-12-01T00:00:00Z"),
    )
    conn.execute(
        "INSERT OR REPLACE INTO posts(id, clip_id, account_id, platform, post_url, posted_at, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (101, "clip-101", "yt-main", "youtube", "https://youtube.com/shorts/abc123", "2026-12-10T10:00:00Z", "posted"),
    )
    conn.commit()
    return conn


def _insert_appeal(
    conn: sqlite3.Connection,
    *,
    submission_id: str,
    cr_submission_id: str | None = None,
    post_id: int | None = 101,
    campaign_id: str = "camp-1",
    account_id: str = "yt-main",
    platform: str = "youtube",
    clip_title: str = "Test rejected clip",
    rejection_note: str = "Views look unnatural",
    category: str = "views",
    rejected_at: str | None = None,
    deadline_at: str | None = None,
    org_verified: int = 0,
    state: str = "needs_review",
    verdict: str = "strong",
    reasons: list[str] | None = None,
    next_time: str = "",
    draft: str = "Real organic views from YouTube Shorts feed. Please review the attached Studio proof.",
    files: list[dict[str, Any]] | None = None,
    send_attempted_at: str | None = None,
    sent_at: str | None = None,
    outcome: str | None = None,
    outcome_reason: str | None = None,
    outcome_at: str | None = None,
) -> None:
    now = datetime.now(timezone.utc)
    rej = rejected_at or _iso(now - timedelta(days=2))
    dl = deadline_at or _iso(now + timedelta(days=28))
    ts = _iso(now)
    conn.execute(
        """
        INSERT INTO appeals(
            submission_id, cr_submission_id, post_id, campaign_id, account_id, platform,
            clip_title, rejection_note, category, rejected_at, deadline_at, org_verified,
            state, verdict, reasons_json, next_time, draft, files_json,
            send_attempted_at, sent_at, outcome, outcome_reason, outcome_at,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            submission_id,
            cr_submission_id,
            post_id,
            campaign_id,
            account_id,
            platform,
            clip_title,
            rejection_note,
            category,
            rej,
            dl,
            org_verified,
            state,
            verdict,
            json.dumps(reasons if reasons is not None else ["Organic traffic 82% in Studio."]),
            next_time,
            draft,
            json.dumps(files if files is not None else []),
            send_attempted_at,
            sent_at,
            outcome,
            outcome_reason,
            outcome_at,
            ts,
            ts,
        ),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# 1. Empty / missing home and read-only guarantees
# ---------------------------------------------------------------------------


def test_appeals_list_empty_home_is_readonly_and_creates_nothing(tmp_path: Path) -> None:
    home = tmp_path / "fresh_home"
    home.mkdir()
    before = snapshot_dir(home)

    proc, payload = run_bridge(home, "appeals-list")
    assert proc.returncode == 0
    assert payload["ok"] is True
    assert payload["items"] == []
    assert payload["total"] == 0
    assert payload["total_sent"] == 0
    assert payload["sent_today"] == 0
    assert payload["counts"] == {}
    assert payload["settings"]["mode"] in ("auto", "ask")
    assert payload["settings"]["about"] == ""
    assert snapshot_dir(home) == before


def test_appeals_list_and_show_do_not_mutate_sqlite_or_block_on_loop_lock(tmp_path: Path) -> None:
    home = tmp_path / "ro_home"
    home.mkdir()
    _write_accounts_yaml(home)
    conn = _seed_db(home)
    _insert_appeal(conn, submission_id="sub-ro-1", state="needs_review")
    conn.close()

    with hold_loop_lock(home / "loop.lock"):
        before = snapshot_dir(home)
        _, list_res = run_bridge(home, "appeals-list")
        _, show_res = run_bridge(home, "appeal-show", "--id", "sub-ro-1")
        assert_readonly_sqlite_snapshot(before, snapshot_dir(home), "appeals-list/show")

    assert list_res["ok"] is True
    assert list_res["total"] == 1
    assert show_res["ok"] is True
    assert show_res["appeal"]["submission_id"] == "sub-ro-1"


# ---------------------------------------------------------------------------
# 2. appeals-list and appeal-show full payload, ordering, files, titles, evidence
# ---------------------------------------------------------------------------


def test_appeals_list_serializes_joins_files_first_appeal_and_priority_order(tmp_path: Path) -> None:
    home = tmp_path / "full_home"
    home.mkdir()
    _write_accounts_yaml(home, {"appeals": {"mode": "auto", "about": "Short podcast highlights"}})
    conn = _seed_db(home)

    # Create 5 real files inside AUTOCLIP_HOME/appeals/sub-wait/
    ev_dir = home / "appeals" / "sub-wait"
    ev_dir.mkdir(parents=True)
    real_files = []
    specs = [
        ("studio.pdf", "studio_pdf", b"%PDF-1.4 studio"),
        ("recording.mp4", "screen_recording", b"\x00\x00\x00\x18ftypmp42" + b"0" * 64),
        ("shot1.png", "screenshot", b"\x89PNG\r\n\x1a\n1"),
        ("shot2.png", "screenshot", b"\x89PNG\r\n\x1a\n22"),
        ("shot3.png", "screenshot", b"\x89PNG\r\n\x1a\n333"),
    ]
    for name, kind, blob in specs:
        p = ev_dir / name
        p.write_bytes(blob)
        real_files.append({"path": str(p), "kind": kind})

    now = datetime.now(timezone.utc)
    # Waiting item with 5 files and German title
    german_title = (
        "Donaudampfschifffahrtselektrizitaetenhauptbetriebswerkbauunterbeamtengesellschaft "
        "Kurzclip Analyse"
    )
    _insert_appeal(
        conn,
        submission_id="sub-wait",
        cr_submission_id="cr-wait-99",
        clip_title=german_title,
        state="needs_review",
        verdict="strong",
        reasons=[
            "Studio traffic sources show 84% Shorts feed organic views.",
            "RISK: Paid partnership tag missing on description.",
        ],
        files=real_files,
        deadline_at=_iso(now + timedelta(hours=6)),
    )
    # Settled item with Japanese title and 0 files
    jp_title = "日本語のとても長いクリップタイトルでスペースが一切ない場合の表示崩れと切り詰め挙動の確認テスト用文字列"
    _insert_appeal(
        conn,
        submission_id="sub-skipped",
        clip_title=jp_title,
        state="skipped",
        verdict="weak",
        reasons=["Missing Studio analytics; cannot verify traffic sources."],
        files=[],
    )
    # Feedback change row
    conn.execute(
        "INSERT INTO rejection_feedback(submission_id, campaign_id, account_id, platform, category, action, detail, applied_at, active) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
        ("sub-wait", "camp-1", "yt-main", "youtube", "views", "note", "Add #ad tag on uploads", _iso(now)),
    )
    conn.commit()
    conn.close()

    _, payload = run_bridge(home, "appeals-list")
    assert payload["ok"] is True
    assert payload["total"] == 2
    assert payload["total_sent"] == 0
    assert payload["counts"]["needs_review"] == 1
    assert payload["counts"]["skipped"] == 1
    assert payload["settings"] == {"mode": "auto", "about": "Short podcast highlights"}

    # Waiting item must sort ahead of skipped item
    assert [it["submission_id"] for it in payload["items"]] == ["sub-wait", "sub-skipped"]

    wait_item = payload["items"][0]
    assert wait_item["clip_title"] == german_title
    assert wait_item["campaign_title"] == "Podcast Clip Rewards"
    assert wait_item["post_url"] == "https://youtube.com/shorts/abc123"
    assert payload["total_sent"] == 0
    assert wait_item["can_send"] is True
    assert wait_item["can_skip"] is True
    assert wait_item["already_tried"] is False
    assert wait_item["deadline_passed"] is False
    assert wait_item["days_left"] == 1
    assert len(wait_item["files"]) == 5
    assert all(f["exists"] is True and f["size_bytes"] > 0 for f in wait_item["files"])
    assert wait_item["risks"] == ["Paid partnership tag missing on description."]
    assert payload["changes"][0]["detail"] == "Add #ad tag on uploads"

    # Lookup via cr_submission_id in appeal-show
    _, show_res = run_bridge(home, "appeal-show", "--id", "cr-wait-99")
    assert show_res["ok"] is True
    assert show_res["appeal"]["submission_id"] == "sub-wait"

    # Missing Studio analytics item never claims views are proven real
    skip_item = payload["items"][1]
    assert skip_item["clip_title"] == jp_title
    assert skip_item["files"] == []
    assert any("Missing Studio analytics" in m for m in skip_item["missing"])
    joined_reasons = " ".join(skip_item["reasons"]).lower()
    assert "proven real" not in joined_reasons
    assert "proven organic" not in joined_reasons


def test_first_appeal_flag_turns_false_once_any_appeal_was_sent(tmp_path: Path) -> None:
    home = tmp_path / "second_appeal"
    home.mkdir()
    _write_accounts_yaml(home)
    conn = _seed_db(home)
    now = _iso(datetime.now(timezone.utc))
    _insert_appeal(conn, submission_id="sub-old", state="sent", send_attempted_at=now, sent_at=now)
    _insert_appeal(conn, submission_id="sub-new", state="needs_review")
    conn.close()

    _, payload = run_bridge(home, "appeals-list")
    assert payload["ok"] is True
    assert payload["total_sent"] == 1
    by_id = {it["submission_id"]: it for it in payload["items"]}
    assert by_id["sub-old"]["already_tried"] is True
    assert by_id["sub-new"]["already_tried"] is False


# ---------------------------------------------------------------------------
# 3. Single appeal per clip, ever: appeal-send refuses all attempted/terminal/expired states
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "state,send_attempted,sent_at,expected_code",
    [
        ("sending", "2026-12-26T12:00:00Z", None, "already_sent"),
        ("sent", "2026-12-26T12:00:00Z", "2026-12-26T12:01:00Z", "already_sent"),
        ("send_uncertain", "2026-12-26T12:00:00Z", None, "already_sent"),
        ("won", "2026-12-20T12:00:00Z", "2026-12-20T12:01:00Z", "already_sent"),
        ("lost", "2026-12-20T12:00:00Z", "2026-12-20T12:01:00Z", "already_sent"),
        ("needs_review", "2026-12-26T12:00:00Z", None, "already_sent"),
        ("skipped", None, None, "skipped"),
    ],
)
def test_appeal_send_refuses_second_attempt_crash_uncertain_and_skipped(
    tmp_path: Path,
    state: str,
    send_attempted: str | None,
    sent_at: str | None,
    expected_code: str,
) -> None:
    home = tmp_path / f"send_{state}_{bool(send_attempted)}"
    home.mkdir()
    _write_accounts_yaml(home)
    conn = _seed_db(home)
    _insert_appeal(
        conn,
        submission_id="sub-once",
        state=state,
        send_attempted_at=send_attempted,
        sent_at=sent_at,
    )
    conn.close()

    before = snapshot_dir(home)
    proc, payload = run_bridge(home, "appeal-send", "--id", "sub-once")
    assert_readonly_sqlite_snapshot(before, snapshot_dir(home), f"appeal-send-{state}")

    assert proc.returncode == 0
    assert payload["ok"] is False
    assert payload["code"] == expected_code
    assert EM_DASH not in payload.get("error", "")


def test_appeal_send_refuses_past_30_day_deadline(tmp_path: Path) -> None:
    home = tmp_path / "expired_home"
    home.mkdir()
    _write_accounts_yaml(home)
    conn = _seed_db(home)
    now = datetime.now(timezone.utc)
    _insert_appeal(
        conn,
        submission_id="sub-exp",
        state="needs_review",
        rejected_at=_iso(now - timedelta(days=31)),
        deadline_at=_iso(now - timedelta(hours=1)),
    )
    conn.close()

    proc, payload = run_bridge(home, "appeal-send", "--id", "sub-exp")
    assert proc.returncode == 0
    assert payload["ok"] is False
    assert payload["code"] == "expired"


def test_appeal_send_refuses_empty_draft_and_do_not_appeal_verdict(tmp_path: Path) -> None:
    home = tmp_path / "refuse_draft_verdict"
    home.mkdir()
    _write_accounts_yaml(home)
    conn = _seed_db(home)
    _insert_appeal(conn, submission_id="sub-empty-draft", state="needs_review", draft="   ")
    _insert_appeal(
        conn,
        submission_id="sub-dna",
        state="needs_review",
        verdict="do_not_appeal",
        draft="Valid text that still must not send on do_not_appeal.",
    )
    conn.close()

    _, r1 = run_bridge(home, "appeal-send", "--id", "sub-empty-draft")
    assert r1["ok"] is False
    assert r1["code"] == "send_failed"

    _, r2 = run_bridge(home, "appeal-send", "--id", "sub-dna")
    assert r2["ok"] is False
    assert r2["code"] == "send_failed"


def test_appeal_send_and_show_refuse_unknown_and_missing_ids(tmp_path: Path) -> None:
    home = tmp_path / "missing_id"
    home.mkdir()
    _write_accounts_yaml(home)
    conn = _seed_db(home)
    conn.close()

    for verb in ("appeal-show", "appeal-send", "appeal-skip"):
        _, miss = run_bridge(home, verb)
        assert miss["ok"] is False
        assert miss["code"] == "bad_args"

        _, nf = run_bridge(home, verb, "--id", "does-not-exist-999")
        assert nf["ok"] is False
        assert nf["code"] == "not_found"


# ---------------------------------------------------------------------------
# 4. appeal-skip state transitions and lockouts
# ---------------------------------------------------------------------------


def test_appeal_skip_marks_skipped_and_blocks_future_send(tmp_path: Path) -> None:
    home = tmp_path / "skip_flow"
    home.mkdir()
    _write_accounts_yaml(home)
    conn = _seed_db(home)
    _insert_appeal(conn, submission_id="sub-skip-1", state="needs_review")
    conn.close()

    _, skip_res = run_bridge(home, "appeal-skip", "--id", "sub-skip-1")
    assert skip_res["ok"] is True
    assert skip_res["state"] == "skipped"
    assert skip_res["appeal"]["can_send"] is False
    assert skip_res["appeal"]["can_skip"] is False

    # Verify persisted in SQLite via separate subprocess
    _, show_res = run_bridge(home, "appeal-show", "--id", "sub-skip-1")
    assert show_res["ok"] is True
    assert show_res["appeal"]["state"] == "skipped"

    # Subsequent send must be refused
    _, send_res = run_bridge(home, "appeal-send", "--id", "sub-skip-1")
    assert send_res["ok"] is False
    assert send_res["code"] == "skipped"


@pytest.mark.parametrize("state", ["sending", "sent", "send_uncertain", "won", "lost"])
def test_appeal_skip_refuses_already_tried_states(tmp_path: Path, state: str) -> None:
    home = tmp_path / f"skip_refuse_{state}"
    home.mkdir()
    _write_accounts_yaml(home)
    conn = _seed_db(home)
    _insert_appeal(
        conn,
        submission_id="sub-locked",
        state=state,
        send_attempted_at="2026-12-25T10:00:00Z",
    )
    conn.close()

    before = snapshot_dir(home)
    _, res = run_bridge(home, "appeal-skip", "--id", "sub-locked")
    assert_readonly_sqlite_snapshot(before, snapshot_dir(home), f"appeal-skip-{state}")
    assert res["ok"] is False
    assert res["code"] == "already_sent"


# ---------------------------------------------------------------------------
# 5. appeals-settings-set persistence and input guards
# ---------------------------------------------------------------------------


def test_appeals_settings_set_persists_mode_and_about_preserving_accounts(tmp_path: Path) -> None:
    home = tmp_path / "settings_home"
    home.mkdir()
    yml = _write_accounts_yaml(home)

    _, res1 = run_bridge(
        home,
        "appeals-settings-set",
        "--mode",
        "ask",
        "--about",
        "Short clips from public founder talks",
    )
    assert res1["ok"] is True
    assert res1["settings"] == {"mode": "ask", "about": "Short clips from public founder talks"}

    # Confirm via separate read subprocess and raw YAML
    _, listed = run_bridge(home, "appeals-list")
    assert listed["settings"] == {"mode": "ask", "about": "Short clips from public founder talks"}
    raw = yaml.safe_load(yml.read_text(encoding="utf-8"))
    assert raw["accounts"][0]["id"] == "yt-main"
    assert raw["settings"]["llm"] == "gemini"
    assert raw["settings"]["appeals"]["mode"] == "ask"

    # Switch back to auto and clear about
    _, res2 = run_bridge(home, "appeals-settings-set", "--mode", "auto", "--about", "")
    assert res2["ok"] is True
    assert res2["settings"] == {"mode": "auto", "about": ""}


@pytest.mark.parametrize(
    "args,expected_code",
    [
        ((), "bad_args"),
        (("--mode", "bogus"), "invalid_mode"),
        (("--about", "x" * 241), "invalid_about"),
        (("--about", "line1\nline2"), "invalid_about"),
        (("--about", "-flag-like"), "bad_args"),
        (("--about=-flag-like",), "invalid_about"),
    ],
)
def test_appeals_settings_set_rejects_bad_inputs_without_modifying_yaml(
    tmp_path: Path, args: tuple[str, ...], expected_code: str
) -> None:
    home = tmp_path / "bad_settings"
    home.mkdir()
    yml = _write_accounts_yaml(home)
    before = yml.read_text(encoding="utf-8")

    proc, res = run_bridge(home, "appeals-settings-set", *args)
    assert proc.returncode == 0
    assert res["ok"] is False
    assert res["code"] == expected_code
    assert yml.read_text(encoding="utf-8") == before


def test_unknown_appeal_verbs_and_bad_flags_return_json_error_exit_zero(tmp_path: Path) -> None:
    home = tmp_path / "unknown_verbs"
    home.mkdir()
    for bad in (
        ("appeal-delete", "--id", "sub-1"),
        ("appeal-send", "--id", "sub-1", "--force"),
        ("appeals-list", "--bogus"),
    ):
        proc, res = run_bridge(home, *bad)
        assert proc.returncode == 0
        assert res["ok"] is False
        assert isinstance(res["code"], str) and res["code"]


# ---------------------------------------------------------------------------
# 6. Converted fault reproducers (F1 to F5) as normal behavioral tests
# ---------------------------------------------------------------------------


def test_fault_two_concurrent_sends_must_not_both_submit(tmp_path: Path) -> None:
    home = tmp_path / "race_send"
    home.mkdir()
    _write_accounts_yaml(home)
    conn = _seed_db(home)
    _insert_appeal(conn, submission_id="sub-race", state="needs_review")
    conn.close()

    cfg = load_cfg(home)
    start_barrier = threading.Barrier(2, timeout=5)
    calls = 0
    calls_lock = threading.Lock()

    def slow_sender(appeal_row, draft, files, before_final_click):
        nonlocal calls
        time.sleep(0.08)
        before_final_click({"submitted": True})
        with calls_lock:
            calls += 1
        return {"ok": True, "case_id": f"case-{calls}"}

    def invoke() -> dict[str, Any]:
        start_barrier.wait()
        return appbridge.verb_appeal_send(cfg, appeal_id="sub-race", sender=slow_sender)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(invoke)
        f2 = pool.submit(invoke)
        r1, r2 = f1.result(), f2.result()

    assert calls == 1, f"Two concurrent sends both submitted! calls={calls}, r1={r1}, r2={r2}"
    assert sum(1 for r in (r1, r2) if r.get("ok")) == 1
    assert sum(1 for r in (r1, r2) if not r.get("ok")) == 1


def test_fault_draft_over_500_chars_must_not_be_marked_can_send(tmp_path: Path) -> None:
    home = tmp_path / "long_draft"
    home.mkdir()
    _write_accounts_yaml(home)
    conn = _seed_db(home)
    _insert_appeal(conn, submission_id="sub-800", state="needs_review", draft="A" * 800)
    conn.close()

    _, res = run_bridge(home, "appeal-show", "--id", "sub-800")
    assert res["ok"] is True
    assert res["appeal"]["can_send"] is False
    assert res["appeal"]["draft_max_chars"] == 500
    assert res["appeal"]["draft_len"] == 800
    assert res["appeal"]["send_block_reason"]


def test_fault_mode_off_supported_and_not_collapsed_to_ask(tmp_path: Path) -> None:
    home = tmp_path / "mode_off"
    home.mkdir()
    _write_accounts_yaml(home, {"appeals": {"mode": "off", "about": ""}})

    _, listed = run_bridge(home, "appeals-list")
    assert listed["settings"]["mode"] == "off"

    _, updated = run_bridge(home, "appeals-settings-set", "--mode", "off")
    assert updated["ok"] is True
    assert updated["settings"]["mode"] == "off"


def test_fault_do_not_appeal_verdict_must_not_report_can_send_true(tmp_path: Path) -> None:
    home = tmp_path / "dna_can_send"
    home.mkdir()
    _write_accounts_yaml(home)
    conn = _seed_db(home)
    _insert_appeal(
        conn,
        submission_id="sub-dna-flag",
        state="needs_review",
        verdict="do_not_appeal",
        draft="Draft text present on a do_not_appeal row.",
    )
    conn.close()

    _, res = run_bridge(home, "appeal-show", "--id", "sub-dna-flag")
    assert res["ok"] is True
    assert res["appeal"]["can_send"] is False


def test_fault_appeal_files_outside_appeals_dir_not_exposed(tmp_path: Path) -> None:
    home = tmp_path / "leak_file"
    home.mkdir()
    secret = _write_accounts_yaml(home)
    conn = _seed_db(home)
    _insert_appeal(
        conn,
        submission_id="sub-leak",
        state="needs_review",
        files=[{"path": str(secret), "kind": "studio_pdf"}],
    )
    conn.close()

    _, res = run_bridge(home, "appeal-show", "--id", "sub-leak")
    assert res["ok"] is True
    assert res["appeal"]["files"] == []
    assert res["appeal"]["can_send"] is False
    assert res["appeal"]["file_problem"]
