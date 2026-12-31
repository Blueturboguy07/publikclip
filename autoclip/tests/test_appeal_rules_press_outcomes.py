"""Independent blind rule tests for AP34 and AP25 post-press outcomes.

Tests every page outcome after clicking Start appeal in real headless Chromium
against LocalAppealSite: nothing shown, general message, another case, unreadable
case, sign-in redirect, lost form, right case with appeal date, right case
without appeal date, right case with newly visible success message, and sender
acknowledgement without prior click intent.
"""
from __future__ import annotations

import json
import random
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from autoclip import appeal, appbridge, cli, db
from autoclip.config import Account, Config, load as load_cfg
from autoclip.types import Campaign
from appeal_site_kit import LocalAppealSite, SupportCase, patch_appeal_browser


@pytest.fixture(autouse=True)
def guards():
    """Real headless Chromium needs subprocess and loopback sockets."""
    yield


NOW = datetime(2026, 12, 28, 3, 30, 0, tzinfo=timezone.utc)


def _setup_home(tmp_path: Path, *, mode: str = "auto") -> Config:
    home = tmp_path / "home"
    data_dir = tmp_path / "data"
    cr_prof = home / "profiles" / "marketplace_contentrewards"
    yt_prof = home / "profiles" / "yt_press"
    for d in (home, data_dir, cr_prof, yt_prof):
        d.mkdir(parents=True, exist_ok=True)
    yaml_data = {
        "accounts": [
            {
                "id": "yt_press",
                "platform": "youtube",
                "handle": "@ytpress",
                "channel_id": "UCpress1234567890abc",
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


def _make_evidence_files(cfg: Config, sub_id: str) -> list[dict[str, Any]]:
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
                    "clip": {"caption": "Clutch highlight #ad", "title": "Clutch highlight", "hashtags": ["#ad"], "paid_label": False},
                }
            }
        ),
        encoding="utf-8",
    )
    return [{"kind": "studio_pdf", "path": str(pdf), "size_bytes": pdf.stat().st_size, "mime": "application/pdf"}]


def _seed_prior_sent(conn: sqlite3.Connection, *, days_ago: int = 3) -> None:
    ts = (NOW - timedelta(days=days_ago)).isoformat()
    conn.execute(
        "INSERT INTO appeals(submission_id, campaign_id, account_id, platform, category, state, verdict, "
        "organic_proven, sent_at, send_attempted_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("sub_prior", "camp_prior", "yt_press", "youtube", "engagement", "sent", "strong", 1, ts, ts, ts, ts),
    )
    conn.commit()


def _seed_ready_appeal(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    sub_id: str = "sub_p1",
    cr_sub_id: str = "a1b2c3d4-5555-6666-7777-888899990000",
    case_id: str | None = None,
    draft: str = "Organic Shorts views at 94.2% with 74.3% stayed to watch. Studio proof PDF attached.",
    state: str = "ready",
) -> list[dict[str, Any]]:
    camp = Campaign(
        id="camp_press",
        source="contentrewards",
        url="https://contentrewards.com/c/camp_press",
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
        (clip_id, "camp_press", f"{clip_id}.mp4", json.dumps({"caption": "Clutch highlight #ad", "title": "Clutch highlight"}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (clip_id, "yt_press", "youtube", f"idem-{sub_id}", f"https://www.youtube.com/shorts/Prs{sub_id[-7:]:0<7}", "published", (NOW - timedelta(days=5)).isoformat()),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (sub_id, cr_sub_id, post_id, "camp_press", "submitted", "rejected", "Suspected botted views", (NOW - timedelta(days=2)).isoformat()),
    )
    files = _make_evidence_files(cfg, sub_id)
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, cr_submission_id, post_id, campaign_id, account_id, platform, clip_title, "
        "rejection_note, category, rejected_at, deadline_at, org_verified, case_id, state, verdict, "
        "reasons_json, draft, draft_revision, evidence_dir, files_json, organic_proven, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            cr_sub_id,
            post_id,
            "camp_press",
            "yt_press",
            "youtube",
            "Clutch Highlight",
            "Suspected botted views",
            "engagement",
            (NOW - timedelta(days=2)).isoformat(),
            (NOW + timedelta(days=28)).isoformat(),
            0,
            case_id,
            state,
            "strong",
            json.dumps(["Studio shows 94.2% organic Shorts feed traffic."]),
            draft,
            1,
            str(cfg.appeals_dir / sub_id),
            json.dumps(files),
            1,
            (NOW - timedelta(days=2)).isoformat(),
            (NOW - timedelta(days=2)).isoformat(),
        ),
    )
    conn.commit()
    return files


def _assert_no_second_send_any_entry(
    conn: sqlite3.Connection,
    cfg: Config,
    site: LocalAppealSite,
    sub_id: str,
    expected_subs: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify loop, CLI, and app bridge all refuse a second send and site receives nothing new."""
    # 1. Loop entry point
    appeal.run_stage(
        conn,
        cfg,
        now=NOW + timedelta(minutes=15),
        outcome_reader=lambda *_a, **_k: {"outcome": "pending"},
        notifier=lambda *_a, **_k: None,
    )
    assert len(site.submissions) == expected_subs, "Loop sent a second appeal!"

    # 2. App bridge entry point
    app_res = appbridge.dispatch(cfg, ["appeal-send", "--id", sub_id])
    assert app_res["ok"] is False, f"App bridge allowed a second send: {app_res}"
    assert len(site.submissions) == expected_subs, "App bridge sent a second appeal!"

    # 3. CLI entry point
    monkeypatch.setenv("AUTOCLIP_HOME", str(cfg.home))
    rc = cli.main(["appeal", "send", sub_id, "--json"])
    assert rc != 0 or len(site.submissions) == expected_subs
    assert len(site.submissions) == expected_subs, "CLI sent a second appeal!"


# ---------------------------------------------------------------------------
# 1. Confirmed post-press outcomes (same case with date, without date, success msg)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "post_submit_mode",
    ["with_date", "no_date_status", "success_msg_same_case"],
)
def test_ap34_confirmed_post_press_outcomes_mark_sent_expose_draft_and_block_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    post_submit_mode: str,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    draft_text = 'Real organic views at 94.2% "Shorts feed" with proof attached.'
    try:
        _seed_prior_sent(conn, days_ago=4)
        _seed_ready_appeal(conn, cfg, sub_id="sub_ok", draft=draft_text)

        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
            site.support_post_submit_mode = post_submit_mode

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_ok", now=NOW)
                assert res["ok"] is True, f"Expected confirmed send for mode={post_submit_mode}: {res}"
                assert len(site.submissions) == 1
                assert site.submissions[0]["case_id"] == "a1b2c3d4"
                assert site.submissions[0]["text"] == draft_text

                # DB state
                row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_ok'").fetchone())
                assert row["state"] == "sent"
                assert row["sent_at"] is not None
                assert row["send_attempted_at"] is not None
                assert row["attempted_draft"] == draft_text

                # What the app is told
                shown = appbridge.verb_appeal_show(cfg, appeal_id="sub_ok", now=NOW)
                assert shown["ok"] is True
                ap = shown["appeal"]
                assert ap["state"] == "sent"
                assert ap["sent_at"] is not None
                assert ap["send_attempted_at"] is not None
                assert ap["sent_draft"] == draft_text
                assert ap["can_send"] is False

                listed = appbridge.verb_appeals_list(cfg, now=NOW)
                assert listed["ok"] is True
                listed_item = next(x for x in listed["items"] if x["submission_id"] == "sub_ok")
                assert listed_item["sent_draft"] == draft_text
                assert listed_item["can_send"] is False

                # Outcome follower later resolves it when case moves to Done/won
                seen_ids: list[str] = []

                def fake_outcome_reader(arow: dict[str, Any]) -> dict[str, Any]:
                    seen_ids.append(arow["submission_id"])
                    return {"outcome": "won", "reason": "Approved after review"}

                f_out = appeal.follow_outcomes(conn, cfg, now=NOW + timedelta(hours=4), outcome_reader=fake_outcome_reader)
                assert "sub_ok" in seen_ids, f"Outcome follower did not follow sent appeal: {f_out}"
                after_row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_ok'").fetchone())
                assert after_row["state"] == "won"
                assert after_row["outcome"] == "won"

                # No second send can happen across loop, app, or CLI
                _assert_no_second_send_any_entry(conn, cfg, site, "sub_ok", 1, monkeypatch)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. Unconfirmed post-press outcomes: nothing, general message, other case,
#    unreadable case, sign-in redirect, lost form, server 500
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "post_submit_mode,fail_500",
    [
        ("nothing", False),
        ("general_msg", False),
        ("other_case", False),
        ("unreadable_case", False),
        ("sign_in", False),
        ("lost_form", False),
        ("normal", True),
    ],
)
def test_ap34_unconfirmed_post_press_outcomes_leave_send_uncertain_no_sent_at_and_no_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    post_submit_mode: str,
    fail_500: bool,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    draft_text = "Organic Shorts views at 94.2%. Please review attached proof."
    try:
        _seed_prior_sent(conn, days_ago=4)
        _seed_ready_appeal(conn, cfg, sub_id="sub_unc", draft=draft_text)

        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
            site.support_post_submit_mode = post_submit_mode
            site.support_other_case_id = "ffff9999"
            site.support_fail_after_record = fail_500

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_unc", now=NOW)
                assert res["ok"] is False, (
                    f"AP34 violated: unconfirmed post-press mode={post_submit_mode} fail_500={fail_500} returned ok=True: {res}"
                )
                assert len(site.submissions) == 1

                # DB state: send_uncertain, NO sent_at, send_attempted_at set, attempted_draft saved
                row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_unc'").fetchone())
                assert row["state"] == "send_uncertain", (
                    f"Expected send_uncertain for mode={post_submit_mode}, got {row['state']!r}"
                )
                assert row["sent_at"] is None, f"AP34 forbids sent_at on unconfirmed outcome ({post_submit_mode})"
                assert row["send_attempted_at"] is not None
                assert row["attempted_draft"] == draft_text

                # What the app is told: uncertain state, can_send=False, sent_draft=None (AP37: only when sent_at exists)
                shown = appbridge.verb_appeal_show(cfg, appeal_id="sub_unc", now=NOW)
                assert shown["ok"] is True
                ap = shown["appeal"]
                assert ap["state"] == "send_uncertain"
                assert ap["sent_at"] is None
                assert ap["send_attempted_at"] is not None
                assert ap["sent_draft"] is None, (
                    f"AP37 requires sent_draft=None when sent_at is absent, got {ap['sent_draft']!r}"
                )
                assert ap["can_send"] is False

                # Status summary reflects send_uncertain and no sent_at
                summary = appeal.status_summary(conn, cfg, now=NOW)
                all_items = list(summary.get("recent") or []) + list(summary.get("pending_review") or [])
                matched = [x for x in all_items if x.get("submission_id") == "sub_unc"]
                assert matched and matched[0]["state"] == "send_uncertain"
                assert matched[0]["sent_at"] is None

                # No second send can happen across loop, app, or CLI
                _assert_no_second_send_any_entry(conn, cfg, site, "sub_unc", 1, monkeypatch)

                # Outcome follower still checks send_uncertain appeals and updates if a decision arrives
                followed: list[str] = []

                def later_reader(arow: dict[str, Any]) -> dict[str, Any]:
                    followed.append(arow["submission_id"])
                    return {"outcome": "pending"}

                appeal.follow_outcomes(conn, cfg, now=NOW + timedelta(hours=3), outcome_reader=later_reader)
                assert "sub_unc" in followed, "Outcome follower must check send_uncertain appeals"
                assert len(site.submissions) == 1
                still = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_unc'").fetchone())
                assert still["state"] == "send_uncertain"
                assert still["sent_at"] is None

                # When outcome_reader later reports won, state resolves to won without fabricating sent_at or resending
                appeal.follow_outcomes(
                    conn,
                    cfg,
                    now=NOW + timedelta(hours=6),
                    outcome_reader=lambda arow: {"outcome": "won", "reason": "Paid after review"}
                    if arow["submission_id"] == "sub_unc"
                    else {"outcome": "pending"},
                )
                assert len(site.submissions) == 1
                resolved = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_unc'").fetchone())
                assert resolved["state"] == "won"
                assert resolved["outcome"] == "won"
                assert resolved["sent_at"] is None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. AP34: Sender acknowledgement WITHOUT prior click intent never records success
# ---------------------------------------------------------------------------
def test_ap34_sender_ack_without_click_intent_never_records_sent(tmp_path: Path) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn, days_ago=4)
        _seed_ready_appeal(conn, cfg, sub_id="sub_nointent")

        # Buggy/malicious sender returns ok=True, clicked=True WITHOUT calling before_final_click
        def ack_without_intent(row, draft, files, before_final_click):
            return {"ok": True, "clicked": True, "confirmed": True, "case_id": "a1b2c3d4"}

        res = appeal.send_appeal(conn, cfg, "sub_nointent", now=NOW, sender=ack_without_intent)
        assert res["ok"] is False, f"AP34 violated: ack without prior click intent succeeded: {res}"

        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_nointent'").fetchone())
        assert row["state"] != "sent", "AP34 violated: state became sent without click intent!"
        assert row["sent_at"] is None, "AP34 violated: sent_at set without click intent!"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. Fixed-seed generated-input state test (AP34)
# ---------------------------------------------------------------------------
def test_ap34_seeded_post_press_outcome_sequences(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(3420261228)
    modes = [
        ("with_date", True),
        ("no_date_status", True),
        ("success_msg_same_case", True),
        ("nothing", False),
        ("general_msg", False),
        ("other_case", False),
        ("sign_in", False),
    ]
    rng.shuffle(modes)

    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn, days_ago=10)
        with LocalAppealSite() as site:
            with patch_appeal_browser(monkeypatch, site):
                for idx, (mode, expect_confirmed) in enumerate(modes):
                    sub_id = f"sub_seed34_{idx}"
                    cid = f"34{idx:06x}"
                    _seed_ready_appeal(
                        conn,
                        cfg,
                        sub_id=sub_id,
                        cr_sub_id=f"{cid}-1111-2222-3333-444455556666",
                        draft=f"Seeded appeal {idx} with organic proof.",
                    )
                    site.support_cases = [SupportCase(case_id=cid, campaign_title="Foltyn Clipping")]
                    site.support_post_submit_mode = mode
                    before_count = len(site.submissions)

                    res = appeal.send_appeal(conn, cfg, sub_id, now=NOW + timedelta(days=idx + 1))
                    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
                    shown = appbridge.verb_appeal_show(cfg, appeal_id=sub_id, now=NOW + timedelta(days=idx + 1))
                    ap = shown["appeal"]

                    assert len(site.submissions) == before_count + 1
                    assert row["send_attempted_at"] is not None
                    assert ap["can_send"] is False

                    if expect_confirmed:
                        assert res["ok"] is True
                        assert row["state"] == "sent"
                        assert row["sent_at"] is not None
                        assert ap["sent_draft"] == f"Seeded appeal {idx} with organic proof."
                    else:
                        assert res["ok"] is False
                        assert row["state"] == "send_uncertain"
                        assert row["sent_at"] is None
                        assert ap["sent_draft"] is None

                    # Immediate retry must be refused with zero extra site submissions
                    retry = appeal.send_appeal(conn, cfg, sub_id, now=NOW + timedelta(days=idx + 1, minutes=5))
                    assert retry["ok"] is False
                    assert len(site.submissions) == before_count + 1
    finally:
        conn.close()
