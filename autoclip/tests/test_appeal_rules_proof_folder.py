"""Independent rule tests for damaged proof folders before sending (AP7, AP13, AP23, AP27).

Derived strictly from docs/INVARIANTS.md. Puts the stored proof folder into
every damaged state a real computer can leave (missing evidence.json, empty
file, cut-off JSON, valid JSON of the wrong shape, entries naming files that
are gone or empty, and a folder where a file should be). For every state,
verifies outcomes only: nothing is sent to LocalAppealSite, SQLite stays safe
in needs_review with empty send timestamps, the owner receives a plain reason,
and rebuilding the proof folder lets the appeal continue and send cleanly.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from autoclip import appeal, db, loop
from autoclip.config import Account, Config
from autoclip.types import Campaign
from appeal_site_kit import LocalAppealSite, SupportCase, patch_appeal_browser


@pytest.fixture(autouse=True)
def guards():
    """Allow local HTTP server and headless Chromium subprocesses."""
    yield


NOW = datetime(2026, 12, 27, 15, 0, tzinfo=timezone.utc)

RAW_EXCEPTION_MARKERS = (
    "Traceback (most recent call last)",
    "AttributeError",
    "TypeError",
    "KeyError",
    "IsADirectoryError",
    "FileNotFoundError",
    "JSONDecodeError",
)


def _cfg(tmp_path: Path, *, mode: str = "auto") -> Config:
    home = tmp_path / "home"
    yt_prof = home / "profiles" / "yt_pf"
    cr_prof = home / "profiles" / "marketplace_contentrewards"
    for d in (yt_prof, cr_prof):
        d.mkdir(parents=True, exist_ok=True)
    cfg = Config(
        home=home,
        data_dir=tmp_path / "data",
        accounts=[
            Account(
                id="yt_pf",
                platform="youtube",
                handle="@ytpf",
                channel_id="UCexpected1234567890",
                profile_dir=yt_prof,
                niche="",
                active=True,
            )
        ],
        settings={
            "default_accounts": ["yt_pf"],
            "appeals": {"mode": mode, "max_per_day": 1, "record_video": False},
        },
    )
    cfg.ensure_dirs()
    cr2 = home / "profiles" / "contentrewards"
    cr2.mkdir(parents=True, exist_ok=True)
    cfg.settings["marketplace_profile_dir"] = str(cr2)
    return cfg


def _quiet_unrelated_stages(conn: sqlite3.Connection, st: loop.State, now: datetime) -> None:
    for name, hrs in (
        ("scout", 6.0),
        ("track", 6.0),
        ("warmup_check", 1.0),
        ("rule_links", 6.0),
        ("member_rules", 6.0),
        ("research", 24.0),
    ):
        loop.mark_ran(conn, name, True, hrs, now)
    db.kv_set(conn, "last:digest_date", now.astimezone().date().isoformat())
    db.kv_set(conn, "rsi:last_run", now.isoformat())
    db.kv_set(conn, "research:last_run", now.isoformat())
    st.keepalive_checked_at = now
    done_fut: Future = Future()
    done_fut.set_result({})
    st.future = done_fut


def _write_clean_proof_folder(folder: Path, campaign_title: str = "Foltyn Clipping") -> list[dict]:
    """Write a complete, valid proof folder (removing any stray folders in file slots)."""
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True, exist_ok=True)

    pdf = folder / "studio_all_clips.pdf"
    pdf.write_bytes(b"%PDF-1.4\n1 0 obj <<>> endobj\ntrailer <<>>\n%%EOF\n")
    shot = folder / "shot1.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x07" * 64)

    (folder / "evidence.json").write_text(
        json.dumps(
            {
                "evidence": {
                    "submission": {
                        "category": "engagement",
                        "rejection_note": "Low engagement / suspected botted views",
                        "platform": "youtube",
                        "campaign_title": campaign_title,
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
                            "youtube_search": 3.1,
                            "external": 0.8,
                            "direct_or_unknown": 0.4,
                        },
                        "organic_share_pct": 97.3,
                        "external_plus_direct_pct": 1.2,
                    },
                    "rules": {"campaign_page_text": "Post gameplay highlights.", "linked_doc_text": ""},
                    "clip": {"caption": "Highlight #ad", "title": "Highlight", "hashtags": ["#ad"], "paid_label": False},
                }
            }
        ),
        encoding="utf-8",
    )
    return [
        {"kind": "studio_pdf", "path": str(pdf), "bytes": pdf.stat().st_size},
        {"kind": "screenshot", "path": str(shot), "bytes": shot.stat().st_size},
    ]


def _seed_prior_and_ready_appeal(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    sub_id: str = "sub_pf1",
    case_id: str = "f1234567",
) -> Path:
    db.upsert_campaign(
        conn,
        Campaign(
            id="camp_pf",
            source="contentrewards",
            url="https://contentrewards.com/c/camp_pf",
            title="Foltyn Clipping",
            brief_text="Post gameplay highlights.",
            score_factors={"inputs": {"org_verified": False}},
            status="joined",
            platforms=["youtube"],
        ),
    )
    # Seed an old prior sent appeal (> 3 days ago) so auto-send is active
    old_ts = (NOW - timedelta(days=4)).isoformat()
    old_dir = cfg.appeals_dir / "sub_pf_prior"
    old_dir.mkdir(parents=True, exist_ok=True)
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, cr_submission_id, campaign_id, account_id, platform, clip_title, "
        "rejection_note, category, rejected_at, deadline_at, org_verified, case_id, state, "
        "verdict, draft, evidence_dir, files_json, organic_proven, sent_at, send_attempted_at, "
        "created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "sub_pf_prior",
            "00000000-0000-0000-0000-000000000099",
            "camp_pf",
            "yt_pf",
            "youtube",
            "Old Clip",
            "Low engagement",
            "engagement",
            (NOW - timedelta(days=6)).isoformat(),
            (NOW + timedelta(days=24)).isoformat(),
            0,
            "00000099",
            "sent",
            "strong",
            "Prior appeal.",
            str(old_dir),
            "[]",
            1,
            old_ts,
            old_ts,
            old_ts,
            old_ts,
        ),
    )

    clip_id = f"clip_{sub_id}"
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        (clip_id, "camp_pf", f"{clip_id}.mp4", json.dumps({"caption": "Highlight #ad", "title": "Highlight"}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            clip_id,
            "yt_pf",
            "youtube",
            f"idem-{sub_id}",
            "https://www.youtube.com/shorts/PfShort0001",
            "published",
            (NOW - timedelta(days=5)).isoformat(),
        ),
    )
    post_id = int(cur.lastrowid)
    rej = NOW - timedelta(days=2)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at, cr_views, cr_likes, cr_comments) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            f"{case_id}-1111-2222-3333-444455556666",
            post_id,
            "camp_pf",
            "submitted",
            "rejected",
            "Low engagement / suspected botted views",
            rej.isoformat(),
            29400,
            82,
            5,
        ),
    )

    folder = cfg.appeals_dir / sub_id
    files = _write_clean_proof_folder(folder)
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, cr_submission_id, post_id, campaign_id, account_id, platform, clip_title, "
        "rejection_note, category, rejected_at, deadline_at, org_verified, case_id, state, verdict, "
        "draft, evidence_dir, files_json, organic_proven, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            f"{case_id}-1111-2222-3333-444455556666",
            post_id,
            "camp_pf",
            "yt_pf",
            "youtube",
            "Highlight",
            "Low engagement / suspected botted views",
            "engagement",
            rej.isoformat(),
            (rej + timedelta(days=30)).isoformat(),
            0,
            case_id,
            "needs_review",
            "strong",
            "YouTube Studio shows 29,400 views with 94.2% organic Shorts feed traffic. Evidence attached.",
            str(folder),
            json.dumps(files),
            1,
            NOW.isoformat(),
            NOW.isoformat(),
        ),
    )
    conn.commit()
    return folder


def _damage_proof_folder(folder: Path, damage_kind: str) -> None:
    ev_file = folder / "evidence.json"
    shot = folder / "shot1.png"

    if damage_kind == "missing_evidence_json":
        ev_file.unlink()
    elif damage_kind == "empty_evidence_json":
        ev_file.write_text("", encoding="utf-8")
    elif damage_kind == "cutoff_evidence_json":
        ev_file.write_text('{"evidence": {"studio_analytics": {"views": 29400, "traffic_sour', encoding="utf-8")
    elif damage_kind == "wrong_shape_list":
        ev_file.write_text("[1, 2, 3]", encoding="utf-8")
    elif damage_kind == "wrong_shape_string":
        ev_file.write_text('"not an object"', encoding="utf-8")
    elif damage_kind == "wrong_shape_null":
        ev_file.write_text("null", encoding="utf-8")
    elif damage_kind == "wrong_shape_nested_evidence":
        ev_file.write_text('{"evidence": "should be an object"}', encoding="utf-8")
    elif damage_kind == "wrong_shape_studio_list":
        ev_file.write_text('{"evidence": {"studio_analytics": [1, 2, 3]}}', encoding="utf-8")
    elif damage_kind == "evidence_json_is_folder":
        ev_file.unlink()
        ev_file.mkdir()
    elif damage_kind == "missing_attachment_file":
        shot.unlink()
    elif damage_kind == "empty_attachment_file":
        shot.write_bytes(b"")
    elif damage_kind == "attachment_is_folder":
        shot.unlink()
        shot.mkdir()
    else:
        raise ValueError(f"unknown damage_kind={damage_kind}")


def _assert_plain_reason(reasons: list[str], damage_kind: str) -> None:
    non_empty = [r.strip() for r in reasons if r and r.strip()]
    assert non_empty, f"Owner received no reason for damaged proof ({damage_kind})"
    combined = " | ".join(non_empty)
    assert len(combined) >= 8, f"Owner reason too terse for {damage_kind}: {combined!r}"
    for marker in RAW_EXCEPTION_MARKERS:
        assert marker not in combined, (
            f"Owner received raw Python exception instead of plain reason for {damage_kind}: {combined!r}"
        )


# ---------------------------------------------------------------------------
# 1. Every damaged proof folder state through the automatic loop path in real
#    Chromium: nothing sent, plain owner reason, rebuilt folder sends cleanly.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "damage_kind",
    [
        "missing_evidence_json",
        "empty_evidence_json",
        "cutoff_evidence_json",
        "wrong_shape_list",
        "wrong_shape_string",
        "wrong_shape_null",
        "wrong_shape_nested_evidence",
        "wrong_shape_studio_list",
        "evidence_json_is_folder",
        "missing_attachment_file",
        "empty_attachment_file",
        "attachment_is_folder",
    ],
)
def test_damaged_proof_folder_blocks_auto_send_notifies_owner_and_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage_kind: str,
) -> None:
    cfg = _cfg(tmp_path, mode="auto")
    conn = db.connect(cfg)
    folder = _seed_prior_and_ready_appeal(conn, cfg, sub_id="sub_pf1", case_id="f1234567")
    _damage_proof_folder(folder, damage_kind)

    try:
        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id="f1234567", campaign_title="Foltyn Clipping")]

            # Phase A: Damaged proof folder must send nothing and tell the owner plainly
            owner_notices: list[tuple[str, str]] = []
            with patch_appeal_browser(monkeypatch, site):
                stage1 = appeal.run_stage(
                    conn,
                    cfg,
                    now=NOW,
                    notifier=lambda _c, r, why: owner_notices.append((r["submission_id"], why)),
                )

            assert stage1["sent"] == 0, f"Damaged proof ({damage_kind}) must not auto-send: {stage1}"
            assert len(site.submissions) == 0, f"Fake site must receive 0 submissions for {damage_kind}"
            row1 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_pf1'").fetchone())
            assert row1["state"] == "needs_review"
            assert row1["sent_at"] is None
            assert row1["send_attempted_at"] is None

            reasons = [why for sid, why in owner_notices if sid == "sub_pf1"]
            if row1.get("last_error"):
                reasons.append(str(row1["last_error"]))
            _assert_plain_reason(reasons, damage_kind)

            # Phase B: Rebuild the proof folder on disk and re-run the same public path
            _write_clean_proof_folder(folder)
            with patch_appeal_browser(monkeypatch, site):
                stage2 = appeal.run_stage(
                    conn,
                    cfg,
                    now=NOW + timedelta(minutes=15),
                    notifier=lambda *_a, **_k: None,
                )

            assert stage2["sent"] == 1, f"Rebuilt proof folder ({damage_kind}) did not let appeal continue: {stage2}"
            assert len(site.submissions) == 1
            sent_names = sorted(f["name"] for f in site.submissions[0]["files"])
            assert sent_names == ["shot1.png", "studio_all_clips.pdf"]
            row2 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_pf1'").fetchone())
            assert row2["state"] == "sent"
            assert row2["sent_at"] is not None
            assert row2["send_attempted_at"] is not None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. Direct send_appeal with damaged attachment files (missing, empty, folder):
#    must refuse with plain error, send nothing, and send once rebuilt.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "damage_kind",
    [
        "missing_attachment_file",
        "empty_attachment_file",
        "attachment_is_folder",
    ],
)
def test_damaged_attachment_blocks_direct_send_gives_plain_reason_and_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    damage_kind: str,
) -> None:
    cfg = _cfg(tmp_path, mode="ask")
    conn = db.connect(cfg)
    folder = _seed_prior_and_ready_appeal(conn, cfg, sub_id="sub_pf2", case_id="f2345678")
    _damage_proof_folder(folder, damage_kind)

    try:
        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id="f2345678", campaign_title="Foltyn Clipping")]

            with patch_appeal_browser(monkeypatch, site):
                res1 = appeal.send_appeal(conn, cfg, "sub_pf2", now=NOW)

            assert res1["ok"] is False, f"Direct send must refuse damaged attachment ({damage_kind}): {res1}"
            assert len(site.submissions) == 0, f"Fake site must receive nothing for {damage_kind}"
            row1 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_pf2'").fetchone())
            assert row1["state"] == "needs_review"
            assert row1["sent_at"] is None
            assert row1["send_attempted_at"] is None
            _assert_plain_reason([str(res1.get("error") or ""), str(row1.get("last_error") or "")], damage_kind)

            # Rebuild proof folder and send again
            _write_clean_proof_folder(folder)
            with patch_appeal_browser(monkeypatch, site):
                res2 = appeal.send_appeal(conn, cfg, "sub_pf2", now=NOW + timedelta(minutes=10))

            assert res2["ok"] is True, f"Rebuilt proof folder ({damage_kind}) must allow direct send: {res2}"
            assert len(site.submissions) == 1
            sent_names = sorted(f["name"] for f in site.submissions[0]["files"])
            assert sent_names == ["shot1.png", "studio_all_clips.pdf"]
            row2 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_pf2'").fetchone())
            assert row2["state"] == "sent"
            assert row2["sent_at"] is not None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. End-to-end through loop.tick in real Chromium: damaged proof blocks, then
#    rebuilt proof folder sends on the next tick.
# ---------------------------------------------------------------------------
def test_loop_tick_damaged_proof_blocks_then_rebuilt_folder_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path, mode="auto")
    conn = db.connect(cfg)
    st = loop.State()
    folder = _seed_prior_and_ready_appeal(conn, cfg, sub_id="sub_pf_loop", case_id="f3456789")
    _damage_proof_folder(folder, "cutoff_evidence_json")

    try:
        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id="f3456789", campaign_title="Foltyn Clipping")]

            monkeypatch.setattr(loop, "heavy_job", lambda *_a, **_k: {})
            monkeypatch.setattr(loop, "recheck_stage", lambda *_a, **_k: {})
            monkeypatch.setattr(loop, "submit_stage", lambda *_a, **_k: {})
            monkeypatch.setattr(loop, "post_stage", lambda *_a, **_k: {"posted": 0})

            # Tick 1 with damaged proof folder: nothing sent, row stays needs_review
            _quiet_unrelated_stages(conn, st, NOW)
            with patch_appeal_browser(monkeypatch, site):
                loop.tick(conn, cfg, st, now=NOW, check_updates=False)

            assert len(site.submissions) == 0
            row1 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_pf_loop'").fetchone())
            assert row1["state"] == "needs_review"
            assert row1["sent_at"] is None
            summary1 = appeal.status_summary(conn, cfg, NOW)
            assert len(summary1["pending_review"]) >= 1

            # Rebuild proof folder and run Tick 2: appeal sends cleanly to fake site
            _write_clean_proof_folder(folder)
            t2 = NOW + timedelta(hours=2)
            _quiet_unrelated_stages(conn, st, t2)
            with patch_appeal_browser(monkeypatch, site):
                loop.tick(conn, cfg, st, now=t2, check_updates=False)

            assert len(site.submissions) == 1
            assert site.submissions[0]["case_id"] == "f3456789"
            row2 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_pf_loop'").fetchone())
            assert row2["state"] == "sent"
            assert row2["sent_at"] is not None
    finally:
        st.pool.shutdown(wait=False)
        conn.close()
