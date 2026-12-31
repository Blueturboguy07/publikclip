"""Independent rule tests for the appeal daily limit (AP9, AP8, AP1, AP23).

Derived strictly from docs/INVARIANTS.md. Exercises every earlier-appeal state
allowed by the rules (sent with a time, tried with an unclear result and no
sent time, refused before the click, recorded by hand, already appealed), alone
and mixed, across three timing windows (same calendar day, within the last 24
hours across midnight, and just outside both limits), through the public loop
path against LocalAppealSite, plus fixed-seed generated multi-day sequences
checked against a small independent model of the rule.
"""

from __future__ import annotations

import base64
import json
import random
import sqlite3
import urllib.request
from concurrent.futures import Future
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from autoclip import appeal, db, loop
from autoclip.config import Account, Config
from autoclip.types import Campaign
from appeal_site_kit import LocalAppealSite, SupportCase, patch_appeal_browser


@pytest.fixture(autouse=True)
def guards():
    """Allow local HTTP server and headless Chromium subprocesses."""
    yield


BASE_DAY = datetime(2026, 12, 10, 8, 0, 0, tzinfo=timezone.utc)


def _cfg(tmp_path: Path, *, max_per_day: int = 1, mode: str = "auto") -> Config:
    home = tmp_path / "home"
    yt_prof = home / "profiles" / "yt_dl"
    cr_prof = home / "profiles" / "marketplace_contentrewards"
    for d in (yt_prof, cr_prof):
        d.mkdir(parents=True, exist_ok=True)
    cfg = Config(
        home=home,
        data_dir=tmp_path / "data",
        accounts=[
            Account(
                id="yt_dl",
                platform="youtube",
                handle="@ytdl",
                channel_id="UCexpected1234567890",
                profile_dir=yt_prof,
                niche="",
                active=True,
            )
        ],
        settings={
            "default_accounts": ["yt_dl"],
            "appeals": {"mode": mode, "max_per_day": max_per_day, "record_video": False},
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


def _ensure_campaign(conn: sqlite3.Connection, camp_id: str = "camp_dl", title: str = "Foltyn Clipping") -> None:
    db.upsert_campaign(
        conn,
        Campaign(
            id=camp_id,
            source="contentrewards",
            url=f"https://contentrewards.com/c/{camp_id}",
            title=title,
            brief_text="Post gameplay highlights.",
            score_factors={"inputs": {"org_verified": False}},
            status="joined",
            platforms=["youtube"],
        ),
    )


def _seed_prior_sent(conn: sqlite3.Connection, cfg: Config, *, sent_at: datetime, sub_id: str = "sub_seed_prior") -> None:
    """Seed one old sent appeal (> 3 days earlier) so the first-appeal-ever gate is satisfied."""
    _ensure_campaign(conn)
    ts = sent_at.isoformat()
    ev_dir = cfg.appeals_dir / sub_id
    ev_dir.mkdir(parents=True, exist_ok=True)
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, cr_submission_id, campaign_id, account_id, platform, clip_title, "
        "rejection_note, category, rejected_at, deadline_at, org_verified, case_id, state, "
        "verdict, draft, evidence_dir, files_json, organic_proven, sent_at, send_attempted_at, "
        "created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            "00000000-0000-0000-0000-000000000001",
            "camp_dl",
            "yt_dl",
            "youtube",
            "Old Clip",
            "Low engagement",
            "engagement",
            (sent_at - timedelta(days=2)).isoformat(),
            (sent_at + timedelta(days=28)).isoformat(),
            0,
            "00000000",
            "sent",
            "strong",
            "Old appeal.",
            str(ev_dir),
            "[]",
            1,
            ts,
            ts,
            ts,
            ts,
        ),
    )
    conn.commit()


def _seed_ready_appeal(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    sub_id: str,
    case_id: str,
    rejected_at: datetime,
    clip_title: str | None = None,
    campaign_title: str = "Foltyn Clipping",
) -> Path:
    _ensure_campaign(conn, title=campaign_title)
    title = clip_title or f"Clip {sub_id}"
    clip_id = f"clip_{sub_id}"
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        (clip_id, "camp_dl", f"{clip_id}.mp4", json.dumps({"caption": f"{title} #ad", "title": title}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            clip_id,
            "yt_dl",
            "youtube",
            f"idem-{sub_id}",
            f"https://www.youtube.com/shorts/Dl{sub_id[-6:]:0<9}",
            "published",
            (rejected_at - timedelta(days=2)).isoformat(),
        ),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at, cr_views, cr_likes, cr_comments) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            f"{case_id}-1111-2222-3333-444455556666",
            post_id,
            "camp_dl",
            "submitted",
            "rejected",
            "Low engagement / suspected botted views",
            rejected_at.isoformat(),
            29400,
            82,
            5,
        ),
    )

    folder = cfg.appeals_dir / sub_id
    folder.mkdir(parents=True, exist_ok=True)
    pdf = folder / "studio_all_clips.pdf"
    pdf.write_bytes(b"%PDF-1.4\n1 0 obj <<>> endobj\ntrailer <<>>\n%%EOF\n")
    shot = folder / "shot1.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x02" * 48)
    files = [
        {"kind": "studio_pdf", "path": str(pdf), "bytes": pdf.stat().st_size},
        {"kind": "screenshot", "path": str(shot), "bytes": shot.stat().st_size},
    ]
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
                    "clip": {"caption": f"{title} #ad", "title": title, "hashtags": ["#ad"], "paid_label": False},
                }
            }
        ),
        encoding="utf-8",
    )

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
            "camp_dl",
            "yt_dl",
            "youtube",
            title,
            "Low engagement / suspected botted views",
            "engagement",
            rejected_at.isoformat(),
            (rejected_at + timedelta(days=30)).isoformat(),
            0,
            case_id,
            "needs_review",
            "strong",
            "YouTube Studio shows 29,400 views with 94.2% organic Shorts feed traffic. Evidence attached.",
            str(folder),
            json.dumps(files),
            1,
            rejected_at.isoformat(),
            rejected_at.isoformat(),
        ),
    )
    conn.commit()
    return folder


def _post_to_fake_site(site: LocalAppealSite, case_id: str, draft: str, files: list[dict[str, Any]]) -> dict[str, Any]:
    """Send a real HTTP POST to LocalAppealSite /api/support/submit."""
    encoded_files = []
    for f in files:
        p = Path(f["path"])
        raw = p.read_bytes()
        encoded_files.append(
            {
                "name": p.name,
                "size": len(raw),
                "data_b64": base64.b64encode(raw).decode("ascii"),
            }
        )
    payload = json.dumps({"case_id": case_id, "text": draft, "files": encoded_files}).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{site.port}/api/support/submit",
        data=payload,
        headers={"X-Orig-Host": "contentrewards.com", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _make_http_sender(
    site: LocalAppealSite,
    outcome_by_sub: dict[str, str] | None = None,
    default_outcome: str = "sent_with_time",
):
    """Sender that talks over real HTTP to LocalAppealSite and produces the configured outcome."""
    outcomes = outcome_by_sub or {}

    def _sender(
        row: dict[str, Any],
        draft: str,
        files: list[dict[str, Any]],
        before_final_click,
    ) -> dict[str, Any]:
        sub_id = row["submission_id"]
        cid = row.get("case_id") or "00000000"
        mode = outcomes.get(sub_id, default_outcome)

        # Look up the case on LocalAppealSite
        matching = [c for c in site.support_cases if c.case_id == cid]
        if matching and matching[0].appealed.strip().lower() != "not yet":
            return {
                "ok": False,
                "clicked": False,
                "already_appealed": True,
                "reason": "already_appealed",
                "error": f"case {cid} already appealed ({matching[0].appealed})",
            }

        if mode == "already_appealed":
            return {
                "ok": False,
                "clicked": False,
                "already_appealed": True,
                "reason": "already_appealed",
                "error": f"case {cid} already appealed",
            }
        if mode == "refused_before_click":
            return {
                "ok": False,
                "clicked": False,
                "reason": "text_cut",
                "error": "appeal box cut text before final press",
            }
        if mode == "uncertain_no_sent_time":
            before_final_click({"case_id": cid})
            raise RuntimeError("browser connection dropped after pressing Start appeal")

        before_final_click({"case_id": cid})
        _post_to_fake_site(site, cid, draft, files)
        return {"ok": True, "clicked": True, "case_id": cid}

    return _sender


def _produce_earlier_state(
    conn: sqlite3.Connection,
    cfg: Config,
    site: LocalAppealSite,
    *,
    state_kind: str,
    sub_id: str,
    case_id: str,
    at: datetime,
) -> None:
    """Produce each earlier-appeal state through the real public API."""
    _seed_ready_appeal(conn, cfg, sub_id=sub_id, case_id=case_id, rejected_at=at - timedelta(days=2))
    if state_kind == "already_appealed":
        site.support_cases.append(
            SupportCase(case_id=case_id, campaign_title="Foltyn Clipping", appealed="2026-12-08", show_appeal_form=True)
        )
        res = appeal.send_appeal(conn, cfg, sub_id, now=at, sender=_make_http_sender(site))
        assert res["ok"] is False and res.get("reason") == "already_appealed"
    elif state_kind == "recorded_by_hand":
        res = appeal.record_sent_appeal(conn, cfg, sub_id, sent_at=at.isoformat(), case_id=case_id, now=at)
        assert res["ok"] is True
    elif state_kind == "refused_before_click":
        site.support_cases.append(SupportCase(case_id=case_id, campaign_title="Foltyn Clipping"))
        res = appeal.send_appeal(
            conn, cfg, sub_id, now=at, sender=_make_http_sender(site, {sub_id: "refused_before_click"})
        )
        assert res["ok"] is False
    elif state_kind == "uncertain_no_sent_time":
        site.support_cases.append(SupportCase(case_id=case_id, campaign_title="Foltyn Clipping"))
        res = appeal.send_appeal(
            conn, cfg, sub_id, now=at, sender=_make_http_sender(site, {sub_id: "uncertain_no_sent_time"})
        )
        assert res["ok"] is False
    elif state_kind == "sent_with_time":
        site.support_cases.append(SupportCase(case_id=case_id, campaign_title="Foltyn Clipping"))
        res = appeal.send_appeal(conn, cfg, sub_id, now=at, sender=_make_http_sender(site))
        assert res["ok"] is True
    else:
        raise ValueError(f"unknown state_kind={state_kind}")

    # Verify the DB reflects the expected earlier state before testing the next clip
    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
    if state_kind == "sent_with_time":
        assert row["state"] == "sent" and row["sent_at"] is not None
    elif state_kind == "uncertain_no_sent_time":
        assert row["state"] == "send_uncertain" and row["sent_at"] is None and row["send_attempted_at"] is not None
    elif state_kind == "refused_before_click":
        assert row["state"] == "needs_review" and row["sent_at"] is None and row["send_attempted_at"] is None
    elif state_kind == "recorded_by_hand":
        assert row["state"] == "sent" and row["sent_at"] is not None
    elif state_kind == "already_appealed":
        assert row["state"] == "sent" and row["sent_at"] is None and row["send_attempted_at"] is None


COUNTING_STATES = {"sent_with_time", "uncertain_no_sent_time", "recorded_by_hand"}


@dataclass
class DailyLimitModel:
    max_per_day: int = 1
    counted_times: list[datetime] = field(default_factory=list)

    def count_in_window(self, now: datetime) -> int:
        cutoff = now - timedelta(hours=24)
        day_utc = now.astimezone(timezone.utc).date()
        return sum(
            1
            for t in self.counted_times
            if t >= cutoff or t.astimezone(timezone.utc).date() == day_utc
        )

    def may_send_today(self, now: datetime) -> bool:
        return self.count_in_window(now) < self.max_per_day

    def record(self, state_kind: str, at: datetime) -> None:
        if state_kind in COUNTING_STATES:
            self.counted_times.append(at)


# ---------------------------------------------------------------------------
# 1. All 5 earlier states x 3 timing windows (same calendar day, within 24h
#    across midnight, just outside both limits) through the public loop path.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "state_kind",
    [
        "sent_with_time",
        "uncertain_no_sent_time",
        "refused_before_click",
        "recorded_by_hand",
        "already_appealed",
    ],
)
@pytest.mark.parametrize(
    "window_name,t_prev,t_now",
    [
        (
            "same_calendar_day",
            datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc),
        ),
        (
            "within_24h_across_midnight",
            datetime(2026, 12, 10, 22, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc),
        ),
        (
            "just_inside_24h_next_day",
            datetime(2026, 12, 10, 22, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 11, 21, 59, tzinfo=timezone.utc),
        ),
        (
            "just_outside_both_limits",
            datetime(2026, 12, 10, 22, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 11, 22, 1, tzinfo=timezone.utc),
        ),
    ],
)
def test_daily_limit_each_earlier_state_across_all_windows(
    tmp_path: Path,
    state_kind: str,
    window_name: str,
    t_prev: datetime,
    t_now: datetime,
) -> None:
    cfg = _cfg(tmp_path, max_per_day=1)
    conn = db.connect(cfg)
    model = DailyLimitModel(max_per_day=1)
    prior_t = t_prev - timedelta(days=4)
    _seed_prior_sent(conn, cfg, sent_at=prior_t)
    model.record("sent_with_time", prior_t)

    try:
        with LocalAppealSite() as site:
            _produce_earlier_state(
                conn,
                cfg,
                site,
                state_kind=state_kind,
                sub_id="sub_prev",
                case_id="aaaa1111",
                at=t_prev,
            )
            model.record(state_kind, t_prev)
            # If sub_prev was refused before click, skip it so only sub_next is eligible to send
            if state_kind == "refused_before_click":
                appeal.skip_appeal(conn, cfg, "sub_prev", reason="defer prev", now=t_prev)

            _seed_ready_appeal(conn, cfg, sub_id="sub_next", case_id="bbbb2222", rejected_at=t_now - timedelta(days=1))
            site.support_cases.append(SupportCase(case_id="bbbb2222", campaign_title="Foltyn Clipping"))
            subs_before = len(site.submissions)

            owner_notices: list[tuple[str, str]] = []
            appeal.run_stage(
                conn,
                cfg,
                now=t_now,
                sender=_make_http_sender(site),
                outcome_reader=lambda *_a, **_k: {"outcome": "pending"},
                notifier=lambda _c, r, why: owner_notices.append((r["submission_id"], why)),
            )

            expected_send = model.may_send_today(t_now)
            next_row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_next'").fetchone())
            sent_to_site = [s for s in site.submissions[subs_before:] if s["case_id"] == "bbbb2222"]
            summary = appeal.status_summary(conn, cfg, t_now)

            if expected_send:
                assert len(sent_to_site) == 1, (
                    f"Expected site to receive sub_next for state={state_kind} window={window_name}, "
                    f"notices={owner_notices}"
                )
                assert next_row["state"] == "sent"
                assert next_row["sent_at"] is not None
            else:
                assert len(sent_to_site) == 0, (
                    f"Daily limit violated: site received sub_next for state={state_kind} window={window_name}"
                )
                assert next_row["state"] == "needs_review"
                assert next_row["sent_at"] is None
                assert next_row["send_attempted_at"] is None
                # Owner is told plainly why sub_next did not auto-send
                reasons = [why for sid, why in owner_notices if sid == "sub_next"]
                assert reasons, f"Owner was not notified when sub_next waited on daily limit ({state_kind}/{window_name})"
                assert any("limit" in r.lower() or "day" in r.lower() for r in reasons), (
                    f"Owner notice did not state daily limit plainly: {reasons}"
                )
                assert len(summary["pending_review"]) >= 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. Mixed earlier states (max_per_day=1 and max_per_day=2) through public loop path.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "max_per_day,earlier_states,expect_first_sent,expect_second_sent",
    [
        # Two non-counting states same day -> 1st next clip goes out, 2nd is blocked by the 1st
        (1, ["already_appealed", "refused_before_click"], True, False),
        # Non-counting + uncertain attempt -> already at limit 1 -> neither goes out
        (1, ["already_appealed", "uncertain_no_sent_time"], False, False),
        # Non-counting + recorded by hand -> already at limit 1 -> neither goes out
        (1, ["refused_before_click", "recorded_by_hand"], False, False),
        # max_per_day=2 with 1 counting + 2 non-counting -> 1st goes out (hits 2), 2nd blocked
        (2, ["sent_with_time", "already_appealed", "refused_before_click"], True, False),
        # max_per_day=2 with 2 counting (uncertain + hand recorded) -> neither goes out
        (2, ["uncertain_no_sent_time", "recorded_by_hand"], False, False),
    ],
)
def test_daily_limit_mixed_earlier_states(
    tmp_path: Path,
    max_per_day: int,
    earlier_states: list[str],
    expect_first_sent: bool,
    expect_second_sent: bool,
) -> None:
    cfg = _cfg(tmp_path, max_per_day=max_per_day)
    conn = db.connect(cfg)
    t_prev = datetime(2026, 12, 10, 22, 0, tzinfo=timezone.utc)
    t_now = datetime(2026, 12, 11, 5, 0, tzinfo=timezone.utc)  # within 24h across midnight
    _seed_prior_sent(conn, cfg, sent_at=t_prev - timedelta(days=4))

    try:
        with LocalAppealSite() as site:
            for idx, kind in enumerate(earlier_states):
                sid = f"sub_mix_prev_{idx}"
                cid = f"cc00000{idx}"
                _produce_earlier_state(
                    conn, cfg, site, state_kind=kind, sub_id=sid, case_id=cid, at=t_prev + timedelta(minutes=idx * 5)
                )
                if kind == "refused_before_click":
                    appeal.skip_appeal(conn, cfg, sid, reason="defer", now=t_prev + timedelta(minutes=idx * 5))

            _seed_ready_appeal(conn, cfg, sub_id="sub_mix_next_1", case_id="dd111111", rejected_at=t_now - timedelta(days=3))
            _seed_ready_appeal(conn, cfg, sub_id="sub_mix_next_2", case_id="dd222222", rejected_at=t_now - timedelta(days=2))
            site.support_cases.append(SupportCase(case_id="dd111111", campaign_title="Foltyn Clipping"))
            site.support_cases.append(SupportCase(case_id="dd222222", campaign_title="Foltyn Clipping"))
            subs_before = len(site.submissions)

            notices: list[tuple[str, str]] = []
            appeal.run_stage(
                conn,
                cfg,
                now=t_now,
                sender=_make_http_sender(site),
                outcome_reader=lambda *_a, **_k: {"outcome": "pending"},
                notifier=lambda _c, r, why: notices.append((r["submission_id"], why)),
            )

            new_case_ids = {s["case_id"] for s in site.submissions[subs_before:]}
            r1 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_mix_next_1'").fetchone())
            r2 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_mix_next_2'").fetchone())

            assert ("dd111111" in new_case_ids) is expect_first_sent
            assert (r1["state"] == "sent") is expect_first_sent
            assert ("dd222222" in new_case_ids) is expect_second_sent
            assert (r2["state"] == "sent") is expect_second_sent

            # After advancing past 24h from all earlier events, blocked clips can go out
            t_later = t_now + timedelta(hours=25)
            subs_before_later = len(site.submissions)
            appeal.run_stage(
                conn,
                cfg,
                now=t_later,
                sender=_make_http_sender(site),
                outcome_reader=lambda *_a, **_k: {"outcome": "pending"},
                notifier=lambda *_a, **_k: None,
            )
            later_case_ids = {s["case_id"] for s in site.submissions[subs_before_later:]}
            assert len(later_case_ids) >= 1, "Next day outside 24h must allow a waiting appeal to send"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. Real loop.tick + real headless Chromium across all 5 earlier states
#    within 24h across midnight (asserts fake site, DB, and owner status only).
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "state_kind,expect_next_sent",
    [
        ("sent_with_time", False),
        ("uncertain_no_sent_time", False),
        ("recorded_by_hand", False),
        ("refused_before_click", True),
        ("already_appealed", True),
    ],
)
def test_daily_limit_real_loop_tick_and_real_chromium(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state_kind: str,
    expect_next_sent: bool,
) -> None:
    cfg = _cfg(tmp_path, max_per_day=1)
    conn = db.connect(cfg)
    st = loop.State()
    t_prev = datetime(2026, 12, 10, 22, 30, tzinfo=timezone.utc)
    t_now = datetime(2026, 12, 11, 7, 0, tzinfo=timezone.utc)  # 8.5h later, next UTC day
    _seed_prior_sent(conn, cfg, sent_at=t_prev - timedelta(days=4))

    try:
        with LocalAppealSite() as site:
            _seed_ready_appeal(conn, cfg, sub_id="sub_prev_br", case_id="e1000001", rejected_at=t_prev - timedelta(days=2))
            if state_kind == "already_appealed":
                site.support_cases = [
                    SupportCase(
                        case_id="e1000001",
                        campaign_title="Foltyn Clipping",
                        appealed="2026-12-09",
                        show_appeal_form=True,
                    )
                ]
                with patch_appeal_browser(monkeypatch, site):
                    r_prev = appeal.send_appeal(conn, cfg, "sub_prev_br", now=t_prev)
                assert r_prev["ok"] is False and r_prev.get("reason") == "already_appealed"
            elif state_kind == "refused_before_click":
                site.support_cases = [SupportCase(case_id="e1000001", campaign_title="Foltyn Clipping")]
                site.support_drop_file_names = {"shot1.png"}
                site.support_drop_wording = "too_large"
                with patch_appeal_browser(monkeypatch, site):
                    r_prev = appeal.send_appeal(conn, cfg, "sub_prev_br", now=t_prev)
                assert r_prev["ok"] is False
                site.support_drop_file_names = set()
                site.support_drop_wording = "default"
                appeal.skip_appeal(conn, cfg, "sub_prev_br", reason="defer", now=t_prev)
            elif state_kind == "sent_with_time":
                site.support_cases = [SupportCase(case_id="e1000001", campaign_title="Foltyn Clipping")]
                with patch_appeal_browser(monkeypatch, site):
                    r_prev = appeal.send_appeal(conn, cfg, "sub_prev_br", now=t_prev)
                assert r_prev["ok"] is True
            elif state_kind == "uncertain_no_sent_time":
                site.support_cases = [SupportCase(case_id="e1000001", campaign_title="Foltyn Clipping")]
                site.support_fail_after_record = True
                with patch_appeal_browser(monkeypatch, site):
                    r_prev = appeal.send_appeal(conn, cfg, "sub_prev_br", now=t_prev)
                assert r_prev["ok"] is False
                site.support_fail_after_record = False
            elif state_kind == "recorded_by_hand":
                r_prev = appeal.record_sent_appeal(
                    conn, cfg, "sub_prev_br", sent_at=t_prev.isoformat(), case_id="e1000001", now=t_prev
                )
                assert r_prev["ok"] is True

            # Prepare the next clip and run the real loop.tick path
            _seed_ready_appeal(conn, cfg, sub_id="sub_next_br", case_id="e2000002", rejected_at=t_now - timedelta(days=1))
            site.support_cases = [SupportCase(case_id="e2000002", campaign_title="Foltyn Clipping")]
            subs_before = len(site.submissions)

            _quiet_unrelated_stages(conn, st, t_now)
            monkeypatch.setattr(loop, "heavy_job", lambda *_a, **_k: {})
            monkeypatch.setattr(loop, "recheck_stage", lambda *_a, **_k: {})
            monkeypatch.setattr(loop, "submit_stage", lambda *_a, **_k: {})
            monkeypatch.setattr(loop, "post_stage", lambda *_a, **_k: {"posted": 0})

            with patch_appeal_browser(monkeypatch, site):
                loop.tick(conn, cfg, st, now=t_now, check_updates=False)

            sent_next = [s for s in site.submissions[subs_before:] if s["case_id"] == "e2000002"]
            row_next = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_next_br'").fetchone())
            summary = appeal.status_summary(conn, cfg, t_now)

            if expect_next_sent:
                assert len(sent_next) == 1
                assert row_next["state"] == "sent"
                assert row_next["sent_at"] is not None
            else:
                assert len(sent_next) == 0
                assert row_next["state"] == "needs_review"
                assert row_next["sent_at"] is None
                assert row_next["send_attempted_at"] is None
                assert len(summary["pending_review"]) >= 1
    finally:
        st.pool.shutdown(wait=False)
        conn.close()


# ---------------------------------------------------------------------------
# 4. Fixed-seed generated sequence of days and results against a small model
#    of the daily-limit rule, checking fake-site submissions, DB state, and
#    owner notices at every step.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("seed", [11, 22, 33, 44, 55, 66])
@pytest.mark.parametrize("max_per_day", [1, 2])
def test_daily_limit_generated_sequence_matches_model(tmp_path: Path, seed: int, max_per_day: int) -> None:
    rng = random.Random(seed * 10 + max_per_day)
    cfg = _cfg(tmp_path, max_per_day=max_per_day)
    conn = db.connect(cfg)
    model = DailyLimitModel(max_per_day=max_per_day)

    now = BASE_DAY
    prior_t = now - timedelta(days=5)
    _seed_prior_sent(conn, cfg, sent_at=prior_t)
    model.record("sent_with_time", prior_t)

    seq_num = 0
    states_exercised: set[str] = set()
    windows_exercised: set[str] = set()

    try:
        with LocalAppealSite() as site:
            for step in range(36):
                # Advance clock by small, cross-midnight, or >24h jumps
                jump_kind = rng.choice(["same_day", "cross_midnight_24h", "outside_both"])
                if jump_kind == "same_day":
                    step_hours = rng.choice([1, 2, 4])
                    next_now = now + timedelta(hours=step_hours)
                    if next_now.date() == now.date():
                        windows_exercised.add("same_day")
                elif jump_kind == "cross_midnight_24h":
                    # Jump to 03:00 UTC on the next calendar day if within 24h, else +6h
                    next_day_early = datetime(now.year, now.month, now.day, 3, 0, tzinfo=timezone.utc) + timedelta(days=1)
                    if 0 < (next_day_early - now).total_seconds() < 86400:
                        next_now = next_day_early
                        windows_exercised.add("cross_midnight_24h")
                    else:
                        next_now = now + timedelta(hours=6)
                else:
                    next_now = now + timedelta(hours=24, minutes=2)
                    windows_exercised.add("outside_both")
                now = next_now

                # Either record a hand-sent appeal or seed a ready clip and let the loop stage run
                if rng.random() < 0.22:
                    seq_num += 1
                    sid = f"sub_g_{seed}_{max_per_day}_{seq_num}"
                    cid = f"a{seq_num:07x}"
                    _seed_ready_appeal(conn, cfg, sub_id=sid, case_id=cid, rejected_at=now - timedelta(days=1))
                    r_hand = appeal.record_sent_appeal(conn, cfg, sid, sent_at=now.isoformat(), case_id=cid, now=now)
                    assert r_hand["ok"] is True
                    model.record("recorded_by_hand", now)
                    states_exercised.add("recorded_by_hand")
                    row_hand = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sid,)).fetchone())
                    assert row_hand["state"] == "sent" and row_hand["sent_at"] is not None
                    continue

                seq_num += 1
                sid = f"sub_g_{seed}_{max_per_day}_{seq_num}"
                cid = f"b{seq_num:07x}"
                outcome = rng.choice(
                    ["sent_with_time", "uncertain_no_sent_time", "refused_before_click", "already_appealed"]
                )
                _seed_ready_appeal(conn, cfg, sub_id=sid, case_id=cid, rejected_at=now - timedelta(days=1))
                if outcome == "already_appealed":
                    site.support_cases.append(
                        SupportCase(case_id=cid, campaign_title="Foltyn Clipping", appealed="2026-12-09", show_appeal_form=True)
                    )
                else:
                    site.support_cases.append(SupportCase(case_id=cid, campaign_title="Foltyn Clipping"))

                expected_may_try = model.may_send_today(now)
                subs_before = len(site.submissions)
                notices: list[tuple[str, str]] = []

                appeal.run_stage(
                    conn,
                    cfg,
                    now=now,
                    sender=_make_http_sender(site, {sid: outcome}),
                    outcome_reader=lambda *_a, **_k: {"outcome": "pending"},
                    notifier=lambda _c, r, why: notices.append((r["submission_id"], why)),
                )

                new_for_clip = [s for s in site.submissions[subs_before:] if s["case_id"] == cid]
                row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sid,)).fetchone())

                if not expected_may_try:
                    # Blocked by daily limit: site must receive nothing, DB must stay needs_review
                    assert len(new_for_clip) == 0, (
                        f"[seed={seed} cap={max_per_day} step={step}] Daily limit broken: site got {cid}"
                    )
                    assert row["state"] == "needs_review"
                    assert row["sent_at"] is None
                    assert row["send_attempted_at"] is None
                    clip_notices = [w for s_id, w in notices if s_id == sid]
                    assert clip_notices, f"[seed={seed} step={step}] Owner not told why {sid} waited"
                    assert any("limit" in w.lower() or "day" in w.lower() for w in clip_notices)
                    # Defer this waiting clip so the next step tests a clean single candidate
                    appeal.skip_appeal(conn, cfg, sid, reason="deferred for next step", now=now)
                else:
                    states_exercised.add(outcome)
                    if outcome == "sent_with_time":
                        assert len(new_for_clip) == 1
                        assert row["state"] == "sent" and row["sent_at"] is not None
                        model.record("sent_with_time", now)
                    elif outcome == "uncertain_no_sent_time":
                        assert len(new_for_clip) == 0
                        assert row["state"] == "send_uncertain"
                        assert row["sent_at"] is None and row["send_attempted_at"] is not None
                        model.record("uncertain_no_sent_time", now)
                    elif outcome == "refused_before_click":
                        assert len(new_for_clip) == 0
                        assert row["state"] == "needs_review"
                        assert row["sent_at"] is None and row["send_attempted_at"] is None
                        appeal.skip_appeal(conn, cfg, sid, reason="deferred after pre-click refusal", now=now)
                    elif outcome == "already_appealed":
                        assert len(new_for_clip) == 0
                        assert row["state"] == "sent"
                        assert row["sent_at"] is None and row["send_attempted_at"] is None

            assert len(states_exercised) >= 4, f"Too few states exercised for seed={seed}: {states_exercised}"
            assert windows_exercised >= {"same_day", "outside_both"}
    finally:
        conn.close()
