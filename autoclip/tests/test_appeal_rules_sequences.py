"""Seeded stateful sequence tests with an independent reference model.

Exercises multiple appeals across several days with sends that succeed,
crash before or after the final press, are recorded by hand, skipped,
expired, or already appealed, alongside missing, damaged, or changed
evidence files. After every step, the real DB state, click counts, and
auto-send decisions are checked against the independent model.
"""

from __future__ import annotations

import json
import random
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from autoclip import appeal, db
from autoclip.config import Account, Config
from autoclip.types import Campaign

BASE_NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def _cfg(tmp_path: Path, *, mode: str = "auto", max_per_day: int = 1) -> Config:
    home = tmp_path / "home"
    (home / "profiles" / "marketplace_contentrewards").mkdir(parents=True, exist_ok=True)
    cfg = Config(
        home=home,
        data_dir=tmp_path / "data",
        accounts=[
            Account(
                id="yt_seq",
                platform="youtube",
                handle="@ytseq",
                profile_dir=home / "profiles" / "yt_seq",
                niche="gaming",
                active=True,
            )
        ],
        settings={"appeals": {"mode": mode, "max_per_day": max_per_day, "about": ""}},
    )
    cfg.ensure_dirs()
    cr_prof = home / "profiles" / "contentrewards"
    cr_prof.mkdir(parents=True, exist_ok=True)
    cfg.settings["marketplace_profile_dir"] = str(cr_prof)
    return cfg


def _write_evidence(folder: Path, status: str) -> list[dict]:
    folder.mkdir(parents=True, exist_ok=True)
    shot = folder / "shot.png"
    if not shot.exists():
        shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x01" * 48)
    files = [{"kind": "screenshot", "path": str(shot), "bytes": shot.stat().st_size}]
    ev_path = folder / "evidence.json"

    if status == "missing":
        if ev_path.exists():
            ev_path.unlink()
        return files

    if status == "damaged":
        ev_path.write_text("{corrupt json ::: not valid", encoding="utf-8")
        return files

    if status == "changed_low_organic":
        studio = {
            "views": 29400,
            "engaged_views": 14700,
            "stayed_to_watch_pct": 74.3,
            "avg_view_duration_s": 22,
            "watch_time_hours": 142.5,
            "traffic_sources": {
                "shorts_feed": 35.0,
                "youtube_search": 5.0,
                "external": 25.0,
                "other": 35.0,
            },
            "organic_share_pct": 40.0,
            "external_plus_direct_pct": 25.0,
        }
    elif status == "changed_high_external":
        studio = {
            "views": 29400,
            "engaged_views": 14700,
            "stayed_to_watch_pct": 74.3,
            "avg_view_duration_s": 22,
            "watch_time_hours": 142.5,
            "traffic_sources": {
                "shorts_feed": 60.0,
                "external": 40.0,
            },
            "organic_share_pct": 60.0,
            "external_plus_direct_pct": 40.0,
        }
    elif status == "changed_no_metrics":
        studio = {
            "traffic_sources": {
                "shorts_feed": 90.0,
                "youtube_search": 6.0,
                "external": 4.0,
            },
            "organic_share_pct": 96.0,
            "external_plus_direct_pct": 4.0,
        }
    else:
        assert status == "good"
        studio = {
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
        }

    ev_path.write_text(
        json.dumps(
            {
                "evidence": {
                    "submission": {
                        "category": "engagement",
                        "rejection_note": "Low engagement / suspected botted views",
                        "platform": "youtube",
                        "campaign_title": "Foltyn Clipping",
                    },
                    "public_metrics": {"views": 29400, "likes": 82, "comments": 5},
                    "studio_analytics": studio,
                    "rules": {"campaign_page_text": "Post gameplay highlights.", "linked_doc_text": ""},
                    "clip": {"caption": "Highlight #ad", "title": "Highlight", "hashtags": ["#ad"], "paid_label": False},
                }
            }
        ),
        encoding="utf-8",
    )
    return files


@dataclass
class ClipModel:
    sub_id: str
    case_id: str
    rejected_at: datetime
    deadline_at: datetime
    state: str = "needs_review"
    sent_at: datetime | None = None
    send_attempted_at: datetime | None = None
    evidence_status: str = "good"
    attempt_count: int = 0
    server_clicks: int = 0
    already_appealed: bool = False


@dataclass
class AppealSequenceModel:
    clips: dict[str, ClipModel] = field(default_factory=dict)
    prior_sent_times: list[datetime] = field(default_factory=list)
    auto_attempt_times: list[datetime] = field(default_factory=list)
    all_counted_times: list[datetime] = field(default_factory=list)
    max_per_day: int = 1

    def has_prior_sent(self) -> bool:
        if self.prior_sent_times:
            return True
        return any(c.state in ("sent", "won", "lost") for c in self.clips.values())

    def counted_in_day(self, now: datetime) -> int:
        cutoff = now - timedelta(hours=24)
        day_str = now.astimezone(timezone.utc).date()
        n = 0
        for t in self.all_counted_times:
            if t >= cutoff or t.astimezone(timezone.utc).date() == day_str:
                n += 1
        return n

    def can_auto_send(self, clip: ClipModel, now: datetime) -> bool:
        if clip.state != "needs_review":
            return False
        if clip.send_attempted_at is not None or clip.sent_at is not None:
            return False
        if now > clip.deadline_at:
            return False
        if clip.evidence_status != "good":
            return False
        if not self.has_prior_sent():
            return False
        if self.counted_in_day(now) >= self.max_per_day:
            return False
        return True

    def record_counted_time(self, t: datetime, *, is_auto: bool = False) -> None:
        self.all_counted_times.append(t)
        if is_auto:
            self.auto_attempt_times.append(t)


def _ensure_campaign(conn: sqlite3.Connection) -> None:
    camp = Campaign(
        id="camp_seq",
        source="contentrewards",
        url="https://contentrewards.com/c/camp_seq",
        title="Foltyn Clipping",
        brief_text="Post gameplay highlights.",
        score_factors={"inputs": {"org_verified": False}},
        status="joined",
        platforms=["youtube"],
    )
    db.upsert_campaign(conn, camp)


def _seed_prior_sent(conn: sqlite3.Connection, cfg: Config, sent_at: datetime) -> None:
    _ensure_campaign(conn)
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        ("clip_prior", "camp_seq", "clip_prior.mp4", json.dumps({"caption": "Prior #ad", "title": "Prior"}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        ("clip_prior", "yt_seq", "youtube", "idem-prior", "https://www.youtube.com/shorts/Prior000001", "published", (sent_at - timedelta(days=3)).isoformat()),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at, cr_views, cr_likes, cr_comments) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("sub_prior", "00000001-0000-0000-0000-000000000001", post_id, "camp_seq", "submitted", "rejected", "Low engagement", (sent_at - timedelta(days=1)).isoformat(), 20000, 100, 5),
    )
    ev_dir = cfg.appeals_dir / "sub_prior"
    ev_dir.mkdir(parents=True, exist_ok=True)
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, cr_submission_id, post_id, campaign_id, account_id, platform, clip_title, "
        "rejection_note, category, rejected_at, deadline_at, org_verified, case_id, state, verdict, "
        "draft, evidence_dir, files_json, organic_proven, sent_at, send_attempted_at, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "sub_prior",
            "00000001-0000-0000-0000-000000000001",
            post_id,
            "camp_seq",
            "yt_seq",
            "youtube",
            "Prior",
            "Low engagement",
            "engagement",
            (sent_at - timedelta(days=1)).isoformat(),
            (sent_at + timedelta(days=29)).isoformat(),
            0,
            "00000001",
            "sent",
            "strong",
            "Prior appeal.",
            str(ev_dir),
            "[]",
            1,
            sent_at.isoformat(),
            sent_at.isoformat(),
            sent_at.isoformat(),
            sent_at.isoformat(),
        ),
    )
    conn.commit()


def _seed_clip(conn: sqlite3.Connection, cfg: Config, clip: ClipModel) -> None:
    _ensure_campaign(conn)
    clip_id = f"clip_{clip.sub_id}"
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        (clip_id, "camp_seq", f"{clip_id}.mp4", json.dumps({"caption": "Highlight #ad", "title": "Highlight"}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            clip_id,
            "yt_seq",
            "youtube",
            f"idem-{clip.sub_id}",
            f"https://www.youtube.com/shorts/Sq{clip.sub_id[-6:]:0<9}",
            "published",
            (clip.rejected_at - timedelta(days=2)).isoformat(),
        ),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at, cr_views, cr_likes, cr_comments) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            clip.sub_id,
            f"{clip.case_id}-1111-2222-3333-444455556666",
            post_id,
            "camp_seq",
            "submitted",
            "rejected",
            "Low engagement / suspected botted views",
            clip.rejected_at.isoformat(),
            29400,
            82,
            5,
        ),
    )
    folder = cfg.appeals_dir / clip.sub_id
    files = _write_evidence(folder, clip.evidence_status)
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, cr_submission_id, post_id, campaign_id, account_id, platform, clip_title, "
        "rejection_note, category, rejected_at, deadline_at, org_verified, case_id, state, verdict, "
        "draft, evidence_dir, files_json, organic_proven, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            clip.sub_id,
            f"{clip.case_id}-1111-2222-3333-444455556666",
            post_id,
            "camp_seq",
            "yt_seq",
            "youtube",
            "Highlight",
            "Low engagement / suspected botted views",
            "engagement",
            clip.rejected_at.isoformat(),
            clip.deadline_at.isoformat(),
            0,
            clip.case_id,
            "needs_review",
            "strong",
            "Views are 29,400 with 94.2% Shorts feed traffic in YouTube Studio. Evidence attached.",
            str(folder),
            json.dumps(files),
            1,
            clip.rejected_at.isoformat(),
            clip.rejected_at.isoformat(),
        ),
    )
    conn.commit()


def _check_invariants(
    conn: sqlite3.Connection,
    cfg: Config,
    model: AppealSequenceModel,
    now: datetime,
    step_label: str,
) -> None:
    # 1. At most one automatic attempt per rolling 24h window and per UTC calendar day
    auto_sorted = sorted(model.auto_attempt_times)
    for i in range(1, len(auto_sorted)):
        gap = (auto_sorted[i] - auto_sorted[i - 1]).total_seconds()
        assert gap >= 86400, f"[{step_label}] Two automatic attempts within 24h: {auto_sorted[i-1]} and {auto_sorted[i]}"
        assert auto_sorted[i].date() != auto_sorted[i - 1].date(), (
            f"[{step_label}] Two automatic attempts on same UTC day: {auto_sorted[i-1]} and {auto_sorted[i]}"
        )

    # 2. Per-clip state, click count, attempt count, and evidence recheck
    for sub_id, cm in model.clips.items():
        assert cm.attempt_count <= 1, f"[{step_label}] {sub_id} attempted {cm.attempt_count} times"
        assert cm.server_clicks <= 1, f"[{step_label}] {sub_id} clicked {cm.server_clicks} times"

        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
        assert row["state"] == cm.state, (
            f"[{step_label}] {sub_id} state mismatch: db={row['state']} model={cm.state}"
        )
        if cm.already_appealed:
            assert row["state"] == "sent"
            assert row["sent_at"] is None, f"[{step_label}] {sub_id} already_appealed must keep sent_at empty"
            assert row["send_attempted_at"] is None, (
                f"[{step_label}] {sub_id} already_appealed must keep send_attempted_at empty"
            )
            assert cm.server_clicks == 0
        else:
            if cm.sent_at is None:
                assert row["sent_at"] is None
            else:
                assert row["sent_at"] is not None
            if cm.send_attempted_at is None:
                assert row["send_attempted_at"] is None
            else:
                assert row["send_attempted_at"] is not None

        # Evidence recheck and model agreement on can_auto_send
        actual_ok, actual_why = appeal.can_auto_send(conn, cfg, row, now=now)
        expected_ok = model.can_auto_send(cm, now)
        if cm.evidence_status != "good":
            assert actual_ok is False, (
                f"[{step_label}] {sub_id} with evidence={cm.evidence_status} must not auto-send (why={actual_why})"
            )
        if now > cm.deadline_at:
            assert actual_ok is False, f"[{step_label}] expired {sub_id} must not auto-send"
        assert actual_ok is expected_ok, (
            f"[{step_label}] {sub_id} can_auto_send mismatch: actual=({actual_ok}, {actual_why}) "
            f"expected={expected_ok} state={cm.state} ev={cm.evidence_status} now={now.isoformat()} "
            f"deadline={cm.deadline_at.isoformat()} counted={model.counted_in_day(now)}"
        )


@pytest.mark.parametrize("seed", [101, 202, 303, 404, 505, 606])
def test_generated_appeal_sequences_match_independent_model(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    cfg = _cfg(tmp_path, mode="auto", max_per_day=1)
    conn = db.connect(cfg)

    model = AppealSequenceModel(max_per_day=1)
    prior_time = BASE_NOW - timedelta(days=3)
    _seed_prior_sent(conn, cfg, prior_time)
    model.prior_sent_times.append(prior_time)
    model.all_counted_times.append(prior_time)

    # Create 7 appeals with staggered deadlines so some expire mid-sequence
    clip_ids = [f"sub_seq_{seed}_{i}" for i in range(7)]
    for i, sub_id in enumerate(clip_ids):
        rej = BASE_NOW - timedelta(days=rng.randint(1, 26))
        cm = ClipModel(
            sub_id=sub_id,
            case_id=f"{seed:03d}0000{i}",
            rejected_at=rej,
            deadline_at=rej + timedelta(days=30),
            evidence_status="good",
        )
        model.clips[sub_id] = cm
        _seed_clip(conn, cfg, cm)

    now = BASE_NOW
    _check_invariants(conn, cfg, model, now, f"seed={seed}:init")

    ev_modes = [
        "good",
        "missing",
        "damaged",
        "changed_low_organic",
        "changed_high_external",
        "changed_no_metrics",
    ]
    send_outcomes = [
        "succeed",
        "crash_pre_intent",
        "crash_before_press",
        "crash_after_press",
        "already_appealed",
        "pre_click_stop",
    ]

    for step in range(48):
        action = rng.choices(
            ["advance_clock", "mutate_evidence", "auto_stage", "manual_send", "record_sent", "skip"],
            weights=[24, 18, 22, 14, 12, 10],
            k=1,
        )[0]
        label = f"seed={seed}:step={step}:{action}"

        if action == "advance_clock":
            delta_hours = rng.choice([2, 8, 14, 25, 48, 120])
            now = now + timedelta(hours=delta_hours)

        elif action == "mutate_evidence":
            sub_id = rng.choice(clip_ids)
            cm = model.clips[sub_id]
            new_ev = rng.choice(ev_modes)
            cm.evidence_status = new_ev
            _write_evidence(cfg.appeals_dir / sub_id, new_ev)

        elif action == "auto_stage":
            chosen_outcome = rng.choice(send_outcomes)
            invoked: list[tuple[str, str]] = []

            def sim_sender(
                row: dict[str, Any],
                _draft: str,
                _files: list[dict[str, Any]],
                before_final_click,
            ) -> dict[str, Any]:
                sid = row["submission_id"]
                cm = model.clips[sid]
                assert cm.state == "needs_review", f"[{label}] sender called for non-needs_review {sid} ({cm.state})"
                assert cm.evidence_status == "good", f"[{label}] auto-send called with bad evidence {cm.evidence_status}"
                assert now <= cm.deadline_at, f"[{label}] auto-send called for expired {sid}"
                assert cm.attempt_count == 0, f"[{label}] second attempt for {sid}"

                invoked.append((sid, chosen_outcome))
                if chosen_outcome == "already_appealed":
                    return {
                        "ok": False,
                        "clicked": False,
                        "already_appealed": True,
                        "reason": "already_appealed",
                        "error": "already appealed on page",
                    }
                if chosen_outcome == "pre_click_stop":
                    return {
                        "ok": False,
                        "clicked": False,
                        "reason": "text_cut",
                        "error": "readback truncated",
                    }
                if chosen_outcome == "crash_pre_intent":
                    raise RuntimeError("crashed before committing click intent")
                if chosen_outcome == "crash_before_press":
                    before_final_click({"case_id": cm.case_id})
                    raise RuntimeError("crashed right before final press")
                if chosen_outcome == "crash_after_press":
                    before_final_click({"case_id": cm.case_id})
                    cm.server_clicks += 1
                    raise RuntimeError("crashed right after final press")
                before_final_click({"case_id": cm.case_id})
                cm.server_clicks += 1
                return {"ok": True, "clicked": True, "case_id": cm.case_id}

            appeal.run_stage(
                conn,
                cfg,
                now=now,
                sender=sim_sender,
                outcome_reader=lambda *_a, **_k: {"outcome": "pending"},
                notifier=lambda *_a, **_k: None,
            )

            for cm_exp in model.clips.values():
                if cm_exp.state == "needs_review" and now > cm_exp.deadline_at:
                    cm_exp.state = "expired"

            for sid, out in invoked:
                cm = model.clips[sid]
                if out == "already_appealed":
                    cm.state = "sent"
                    cm.already_appealed = True
                elif out in ("pre_click_stop", "crash_pre_intent"):
                    cm.state = "needs_review"
                elif out in ("crash_before_press", "crash_after_press"):
                    cm.state = "send_uncertain"
                    cm.send_attempted_at = now
                    cm.attempt_count += 1
                    model.record_counted_time(now, is_auto=True)
                elif out == "succeed":
                    cm.state = "sent"
                    cm.sent_at = now
                    cm.send_attempted_at = now
                    cm.attempt_count += 1
                    model.record_counted_time(now, is_auto=True)

        elif action == "manual_send":
            sub_id = rng.choice(clip_ids)
            cm = model.clips[sub_id]
            chosen_outcome = rng.choice(send_outcomes)
            called = False

            def sim_manual_sender(
                row: dict[str, Any],
                _draft: str,
                _files: list[dict[str, Any]],
                before_final_click,
            ) -> dict[str, Any]:
                nonlocal called
                called = True
                assert cm.state == "needs_review", f"[{label}] manual sender opened for {sub_id} in state={cm.state}"
                assert now <= cm.deadline_at, f"[{label}] manual sender opened for expired {sub_id}"
                assert cm.attempt_count == 0, f"[{label}] second manual attempt for {sub_id}"
                if chosen_outcome == "already_appealed":
                    return {
                        "ok": False,
                        "clicked": False,
                        "already_appealed": True,
                        "reason": "already_appealed",
                        "error": "already appealed",
                    }
                if chosen_outcome == "pre_click_stop":
                    return {
                        "ok": False,
                        "clicked": False,
                        "reason": "file_not_uploaded",
                        "error": "missing file",
                    }
                if chosen_outcome == "crash_pre_intent":
                    raise RuntimeError("manual crash before committing click intent")
                if chosen_outcome == "crash_before_press":
                    before_final_click({"case_id": cm.case_id})
                    raise RuntimeError("manual crash before click")
                if chosen_outcome == "crash_after_press":
                    before_final_click({"case_id": cm.case_id})
                    cm.server_clicks += 1
                    raise RuntimeError("manual crash after click")
                before_final_click({"case_id": cm.case_id})
                cm.server_clicks += 1
                return {"ok": True, "clicked": True, "case_id": cm.case_id}

            res = appeal.send_appeal(conn, cfg, sub_id, now=now, sender=sim_manual_sender)

            if cm.state != "needs_review" or now > cm.deadline_at:
                assert res["ok"] is False
                assert called is False, f"[{label}] sender must not open for {sub_id} (state={cm.state})"
                if now > cm.deadline_at and cm.state in ("needs_review", "skipped"):
                    cm.state = "expired"
            elif called:
                if chosen_outcome == "already_appealed":
                    assert res["ok"] is False
                    assert res.get("reason") == "already_appealed"
                    cm.state = "sent"
                    cm.already_appealed = True
                elif chosen_outcome in ("pre_click_stop", "crash_pre_intent"):
                    assert res["ok"] is False
                    cm.state = "needs_review"
                elif chosen_outcome in ("crash_before_press", "crash_after_press"):
                    assert res["ok"] is False
                    cm.state = "send_uncertain"
                    cm.send_attempted_at = now
                    cm.attempt_count += 1
                    model.record_counted_time(now, is_auto=False)
                else:
                    assert res["ok"] is True
                    cm.state = "sent"
                    cm.sent_at = now
                    cm.send_attempted_at = now
                    cm.attempt_count += 1
                    model.record_counted_time(now, is_auto=False)

        elif action == "record_sent":
            sub_id = rng.choice(clip_ids)
            cm = model.clips[sub_id]
            res = appeal.record_sent_appeal(
                conn,
                cfg,
                sub_id,
                sent_at=now.isoformat(),
                case_id=cm.case_id,
                now=now,
            )
            if cm.state == "sent":
                assert res["ok"] is True
                assert res.get("changed") is False
            elif cm.state in ("needs_review", "skipped"):
                assert res["ok"] is True
                cm.state = "sent"
                cm.sent_at = now
                cm.send_attempted_at = now
                cm.attempt_count += 1
                model.record_counted_time(now, is_auto=False)
            else:
                row_after = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
                if res["ok"] and row_after["state"] == "sent":
                    cm.state = "sent"
                    if row_after["sent_at"] is not None:
                        cm.sent_at = now
                    if row_after["send_attempted_at"] is not None and cm.send_attempted_at is None:
                        cm.send_attempted_at = now

        elif action == "skip":
            sub_id = rng.choice(clip_ids)
            cm = model.clips[sub_id]
            res = appeal.skip_appeal(conn, cfg, sub_id, reason="operator skipped", now=now)
            if cm.state in ("sent", "sending", "send_uncertain", "won", "lost"):
                assert res["ok"] is False, f"[{label}] skip_appeal must refuse {sub_id} in state={cm.state}"
            elif cm.state in ("needs_review", "skipped", "expired"):
                if res["ok"]:
                    cm.state = "skipped"

        _check_invariants(conn, cfg, model, now, label)

    conn.close()


def test_fixed_seed_sequence_exercises_every_outcome_and_evidence_fault(tmp_path: Path) -> None:
    """Fixed-seed run that guarantees every required event and evidence fault executes."""
    rng = random.Random(20261228)
    cfg = _cfg(tmp_path, mode="auto", max_per_day=1)
    conn = db.connect(cfg)

    model = AppealSequenceModel(max_per_day=1)
    prior_time = BASE_NOW - timedelta(days=3)
    _seed_prior_sent(conn, cfg, prior_time)
    model.prior_sent_times.append(prior_time)
    model.all_counted_times.append(prior_time)

    # 10 appeals spanning fresh to near-deadline so every lifecycle path occurs
    clip_ids = [f"sub_cov_{i}" for i in range(10)]
    for i, sub_id in enumerate(clip_ids):
        rej = BASE_NOW - timedelta(days=2 + i * 2)
        cm = ClipModel(
            sub_id=sub_id,
            case_id=f"c000000{i}",
            rejected_at=rej,
            deadline_at=rej + timedelta(days=30),
            evidence_status="good",
        )
        model.clips[sub_id] = cm
        _seed_clip(conn, cfg, cm)

    now = BASE_NOW
    events_hit: set[str] = set()
    evidence_blocked: set[str] = set()

    # Deterministic schedule + seeded random follow-ups across 12 days
    scripted: list[tuple[str, str, str]] = [
        ("ev", "sub_cov_0", "missing"),
        ("ev", "sub_cov_1", "damaged"),
        ("ev", "sub_cov_2", "changed_low_organic"),
        ("ev", "sub_cov_3", "changed_high_external"),
        ("ev", "sub_cov_4", "changed_no_metrics"),
        ("advance", "", "13"),  # move to 22:00 UTC so next +4h crosses midnight within 24h
        ("auto", "sub_cov_5", "succeed"),
        ("advance", "", "1"),   # 23:00 UTC same day -> blocked by daily cap
        ("auto", "sub_cov_5", "succeed"),
        ("advance", "", "4"),   # 03:00 UTC next day (only 5h elapsed) -> blocked by rolling 24h cap
        ("auto", "sub_cov_5", "succeed"),
        ("advance", "", "20"),  # 23:00 UTC next day (25h elapsed) -> allowed again
        ("auto", "sub_cov_6", "crash_before_press"),
        ("advance", "", "25"),
        ("auto", "sub_cov_7", "crash_after_press"),
        ("advance", "", "25"),
        ("manual", "sub_cov_6", "already_appealed"),
        ("manual", "sub_cov_6", "succeed"),  # second send of already_appealed must not open sender
        ("skip", "sub_cov_0", ""),
        ("record_sent", "sub_cov_1", ""),
        ("advance", "", "720"),  # pushes remaining needs_review clips past 30 days
        ("auto", "sub_cov_5", "succeed"),
    ]

    for idx, (kind, sid, arg) in enumerate(scripted):
        label = f"cov:step={idx}:{kind}:{sid}:{arg}"
        if kind == "advance":
            now = now + timedelta(hours=int(arg))
        elif kind == "ev":
            cm = model.clips[sid]
            cm.evidence_status = arg
            _write_evidence(cfg.appeals_dir / sid, arg)
            row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sid,)).fetchone())
            ok, _ = appeal.can_auto_send(conn, cfg, row, now=now)
            assert ok is False
            evidence_blocked.add(arg)
        elif kind == "auto":
            invoked: list[str] = []

            def _auto_sender(row, _draft, _files, before_final_click):
                rsid = row["submission_id"]
                cm = model.clips[rsid]
                assert cm.evidence_status == "good"
                assert now <= cm.deadline_at
                invoked.append(rsid)
                if arg == "crash_before_press":
                    before_final_click({"case_id": cm.case_id})
                    raise RuntimeError("crash before press")
                if arg == "crash_after_press":
                    before_final_click({"case_id": cm.case_id})
                    cm.server_clicks += 1
                    raise RuntimeError("crash after press")
                before_final_click({"case_id": cm.case_id})
                cm.server_clicks += 1
                return {"ok": True, "clicked": True, "case_id": cm.case_id}

            appeal.run_stage(
                conn,
                cfg,
                now=now,
                sender=_auto_sender,
                outcome_reader=lambda *_a, **_k: {"outcome": "pending"},
                notifier=lambda *_a, **_k: None,
            )
            for cm_exp in model.clips.values():
                if cm_exp.state == "needs_review" and now > cm_exp.deadline_at:
                    cm_exp.state = "expired"
                    events_hit.add("expired")
            for rsid in invoked:
                cm = model.clips[rsid]
                if arg in ("crash_before_press", "crash_after_press"):
                    cm.state = "send_uncertain"
                    cm.send_attempted_at = now
                    cm.attempt_count += 1
                    model.record_counted_time(now, is_auto=True)
                    events_hit.add(arg)
                else:
                    cm.state = "sent"
                    cm.sent_at = now
                    cm.send_attempted_at = now
                    cm.attempt_count += 1
                    model.record_counted_time(now, is_auto=True)
                    events_hit.add("succeed")
        elif kind == "manual":
            cm = model.clips[sid]
            called = False

            def _man_sender(row, _draft, _files, before_final_click):
                nonlocal called
                called = True
                if arg == "already_appealed":
                    return {
                        "ok": False,
                        "clicked": False,
                        "already_appealed": True,
                        "reason": "already_appealed",
                        "error": "already appealed",
                    }
                before_final_click({"case_id": cm.case_id})
                cm.server_clicks += 1
                return {"ok": True, "clicked": True, "case_id": cm.case_id}

            res = appeal.send_appeal(conn, cfg, sid, now=now, sender=_man_sender)
            if cm.state != "needs_review" or now > cm.deadline_at:
                assert res["ok"] is False
                assert called is False
                if now > cm.deadline_at and cm.state in ("needs_review", "skipped"):
                    cm.state = "expired"
            elif called and arg == "already_appealed":
                assert res["ok"] is False
                assert res.get("reason") == "already_appealed"
                cm.state = "sent"
                cm.already_appealed = True
                events_hit.add("already_appealed")
        elif kind == "skip":
            cm = model.clips[sid]
            res = appeal.skip_appeal(conn, cfg, sid, reason="skipped", now=now)
            assert res["ok"] is True
            cm.state = "skipped"
            events_hit.add("skip")
        elif kind == "record_sent":
            cm = model.clips[sid]
            res = appeal.record_sent_appeal(conn, cfg, sid, sent_at=now.isoformat(), case_id=cm.case_id, now=now)
            assert res["ok"] is True
            cm.state = "sent"
            cm.sent_at = now
            cm.send_attempted_at = now
            cm.attempt_count += 1
            model.record_counted_time(now, is_auto=False)
            events_hit.add("record_sent")

        _check_invariants(conn, cfg, model, now, label)

    # Restore good evidence on remaining clips and run 12 seeded random steps
    for rstep in range(12):
        now = now + timedelta(hours=rng.choice([6, 25]))
        sid = rng.choice(clip_ids)
        cm = model.clips[sid]
        if cm.state == "needs_review":
            cm.evidence_status = "good"
            _write_evidence(cfg.appeals_dir / sid, "good")
        _check_invariants(conn, cfg, model, now, f"cov:rand={rstep}")

    assert events_hit >= {
        "succeed",
        "crash_before_press",
        "crash_after_press",
        "already_appealed",
        "record_sent",
        "skip",
        "expired",
    }
    assert evidence_blocked >= {
        "missing",
        "damaged",
        "changed_low_organic",
        "changed_high_external",
        "changed_no_metrics",
    }
    conn.close()
