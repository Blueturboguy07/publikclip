"""Independent rule tests for AP32: a campaign that is over is not appealed.

Every expectation is derived strictly from AP32 in autoclip/docs/INVARIANTS.md.
"""
from __future__ import annotations

import json
import sqlite3
from concurrent.futures import Future
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from autoclip import appeal, compliance, db, loop, remote
from autoclip.config import Account, Config
from autoclip.types import Campaign, ClipRecord

NOW = datetime(2026, 12, 28, 3, 0, 0, tzinfo=timezone.utc)

EXACT_REAL_NOTE = "Campaign ended due to insufficient budget."

NATURAL_CAMPAIGN_OVER_NOTES: list[str] = [
    EXACT_REAL_NOTE,
    "Campaign has ended.",
    "This campaign is over.",
    "Campaign closed before review.",
    "Campaign budget has been exhausted.",
    "Campaign ran out of budget.",
    "No budget remaining for this campaign.",
    "Out of budget; campaign ended.",
    "The campaign budget is depleted.",
    "Campaign pool is empty, no funds left to pay out.",
    "Payout pool exhausted for this campaign.",
    "Campaign finished and all funds have been paid out.",
    "Budget reached 100%, campaign is now closed.",
    "Campaign expired before your clip was approved.",
    "Funding for this campaign has run out.",
    "Campaign no longer active, budget spent.",
]

FAULT_WITH_ENDED_CAMPAIGN_CASES: list[tuple[str, str]] = [
    (
        "Campaign ended due to insufficient budget. Also missing #ad paid promotion disclosure.",
        "disclosure",
    ),
    (
        "Campaign ran out of budget, and clip lacks paid partnership disclosure.",
        "disclosure",
    ),
    (
        "This campaign is over; rejected for missing #sponsored disclosure.",
        "disclosure",
    ),
    (
        "Campaign ended due to insufficient budget; clip also had suspected botted views and low engagement.",
        "engagement",
    ),
    (
        "Campaign budget exhausted. Low engagement rate below campaign minimum.",
        "engagement",
    ),
    (
        "Campaign has ended and fake views were detected on this clip.",
        "engagement",
    ),
    (
        "Campaign ended due to insufficient budget, and account does not meet minimum 5,000 followers.",
        "follower_req",
    ),
    (
        "Campaign closed with no budget left; account has too few followers.",
        "follower_req",
    ),
    (
        "Campaign budget depleted. Account is under the follower requirement.",
        "follower_req",
    ),
]

CAMPAIGN_OR_BUDGET_WORD_ONLY_NOTES: list[str] = [
    "campaign",
    "budget",
    "campaign budget",
    "Did not follow the campaign brief.",
    "Clip does not fit the campaign theme.",
    "Wrong campaign submitted.",
    "Video mentions budget tips instead of the product.",
    "Low-budget editing quality, please improve captions.",
    "Campaign guidelines require a clear hook in the first 3 seconds.",
    "Not aligned with the campaign brand voice.",
    "Budget breakdown clip was off-topic for this campaign.",
    "Campaign hashtag missing from caption.",
]


def _cfg(
    tmp_path: Path,
    *,
    appeal_settings: dict | None = None,
    yt_created_at: date | None = None,
) -> Config:
    home = tmp_path / "home"
    prof = home / "profiles" / "yt_over"
    prof.mkdir(parents=True, exist_ok=True)
    cfg = Config(
        home=home,
        data_dir=tmp_path / "data",
        accounts=[
            Account(
                id="yt_over",
                platform="youtube",
                handle="@ytover",
                channel_id="UCover1234567890abcd",
                profile_dir=prof,
                niche="gaming",
                active=True,
                created_at=yt_created_at,
            ),
        ],
        settings={
            "default_accounts": ["yt_over"],
            "appeals": dict(appeal_settings or {"mode": "auto", "record_video": False}),
        },
    )
    cfg.ensure_dirs()
    return cfg


def _good_studio() -> dict:
    return {
        "views": 22000,
        "engaged_views": 12000,
        "stayed_to_watch_pct": 74.0,
        "avg_view_duration_s": 22,
        "watch_time_hours": 115.0,
        "traffic_sources": {
            "shorts_feed": 84.0,
            "external": 4.0,
            "direct_or_unknown": 2.0,
        },
        "organic_share_pct": 84.0,
        "external_plus_direct_pct": 6.0,
    }


def _base_evidence(*, category: str, note: str, has_disclosure: bool = True) -> dict:
    caption = "Clean highlight #ad" if has_disclosure else "Clean highlight"
    return {
        "submission": {
            "category": category,
            "rejection_note": note,
            "platform": "youtube",
            "campaign_title": "Budget Test Campaign",
        },
        "public_metrics": {
            "views": 22000,
            "likes": 190,
            "comments": 14,
            "account_followers": 8000,
        },
        "studio_analytics": _good_studio(),
        "rules": {
            "campaign_page_text": "Post gameplay highlights from stream.",
            "linked_doc_text": "",
        },
        "clip": {
            "caption": caption,
            "title": "Clean highlight",
            "hashtags": ["#ad"] if has_disclosure else [],
            "paid_label": False,
            "duration_s": 28.0,
        },
    }


def _reason_says_clip_broke_no_rule(reasons: list[str] | tuple[str, ...]) -> bool:
    if not reasons:
        return False
    joined = " ".join(str(r) for r in reasons).lower()
    if "clip" not in joined:
        return False
    markers = (
        "broke no rule",
        "no rule",
        "did not break",
        "didn't break",
        "not break any rule",
        "no violation",
        "not a rule violation",
        "not at fault",
        "nothing wrong",
    )
    return any(m in joined for m in markers)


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


def _seed_prior_sent_appeal(conn: sqlite3.Connection, *, sent_at: datetime) -> None:
    ts = sent_at.isoformat()
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, campaign_id, account_id, platform, category, state, verdict, "
        "organic_proven, sent_at, send_attempted_at, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("sub_prior_ok", "camp_prior", "yt_over", "youtube", "engagement", "sent", "strong", 1, ts, ts, ts, ts),
    )
    conn.commit()


def _seed_rejected_submission(
    conn: sqlite3.Connection,
    *,
    submission_id: str,
    campaign_id: str,
    rejection_note: str,
    reviewed_at: datetime,
    caption: str = "Clean highlight #ad",
) -> None:
    camp = Campaign(
        id=campaign_id,
        source="contentrewards",
        url=f"https://contentrewards.com/c/{campaign_id}",
        title="Ended Budget Campaign",
        cpm_by_platform={"youtube": 3.0},
        brief_text="Post gameplay highlights from stream.",
        score_factors={"inputs": {"org_verified": False}},
        status="joined",
        platforms=["youtube"],
    )
    db.upsert_campaign(conn, camp)
    clip_id = f"clip_{submission_id}"
    conn.execute(
        "INSERT INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        (clip_id, campaign_id, f"{clip_id}.mp4", json.dumps({"caption": caption, "title": "Clean highlight"}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            clip_id,
            "yt_over",
            "youtube",
            f"idem-{submission_id}",
            f"https://www.youtube.com/shorts/Over{submission_id[-7:]:0<7}",
            "published",
            (reviewed_at - timedelta(days=2)).isoformat(),
        ),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, rejection_note, "
        "cr_reviewed_at, cr_views, cr_likes, cr_comments) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            submission_id,
            f"cr-{submission_id}-uuid",
            post_id,
            campaign_id,
            "submitted",
            "rejected",
            rejection_note,
            reviewed_at.isoformat(),
            22000,
            190,
            14,
        ),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# 1. Exact real text + 15 other natural ways a reviewer writes campaign over
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("note", NATURAL_CAMPAIGN_OVER_NOTES)
def test_ap32_natural_campaign_over_wordings_classify_and_verdict_do_not_appeal(note: str) -> None:
    cat = appeal.classify_rejection(note)
    assert cat == "campaign_over", f"Expected category 'campaign_over' for note={note!r}, got {cat!r}"

    ev = _base_evidence(category=cat, note=note, has_disclosure=True)
    res = appeal.decide_verdict(ev)
    assert res["verdict"] == "do_not_appeal", (
        f"Expected verdict 'do_not_appeal' for campaign_over note={note!r}, got {res!r}"
    )
    assert _reason_says_clip_broke_no_rule(res.get("reasons") or []), (
        f"AP32 requires a reason stating the clip broke no rule; got reasons={res.get('reasons')!r}"
    )


# ---------------------------------------------------------------------------
# 2. Real clip fault named alongside ended campaign keeps the real fault
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("note", "expected_category"), FAULT_WITH_ENDED_CAMPAIGN_CASES)
def test_ap32_real_clip_fault_with_ended_campaign_not_classified_campaign_over(
    note: str, expected_category: str
) -> None:
    cat = appeal.classify_rejection(note)
    assert cat != "campaign_over", (
        f"Note naming a real clip fault must not become 'campaign_over': note={note!r}"
    )
    assert cat == expected_category, (
        f"Expected {expected_category!r} for note={note!r}, got {cat!r}"
    )


# ---------------------------------------------------------------------------
# 3. Texts that only contain the word "campaign" or "budget"
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("note", CAMPAIGN_OR_BUDGET_WORD_ONLY_NOTES)
def test_ap32_campaign_or_budget_word_alone_never_gives_campaign_over(note: str) -> None:
    cat = appeal.classify_rejection(note)
    assert cat != "campaign_over", (
        f"Note containing only campaign/budget wording must not classify as 'campaign_over': note={note!r}"
    )


# ---------------------------------------------------------------------------
# 4. Direct feedback and auto-send gate checks for campaign_over
# ---------------------------------------------------------------------------
def test_ap32_campaign_over_records_no_feedback_and_never_auto_sends(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, yt_created_at=date(2026, 1, 1))
    conn = db.connect(cfg)
    try:
        _seed_prior_sent_appeal(conn, sent_at=NOW - timedelta(days=3))
        _seed_rejected_submission(
            conn,
            submission_id="sub_over_direct",
            campaign_id="camp_over_direct",
            rejection_note=EXACT_REAL_NOTE,
            reviewed_at=NOW - timedelta(days=1),
        )
        discovered = appeal.discover_rejections(conn, cfg, now=NOW)
        assert len(discovered) == 1
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_over_direct'").fetchone())
        assert row["category"] == "campaign_over"

        ev = _base_evidence(category="campaign_over", note=EXACT_REAL_NOTE, has_disclosure=True)
        res = appeal.decide_verdict(ev)
        assert res["verdict"] == "do_not_appeal"
        assert _reason_says_clip_broke_no_rule(res.get("reasons") or [])

        # Apply feedback directly: must store zero rows and leave account/campaign unblocked
        row["verdict"] = res["verdict"]
        row["category"] = "campaign_over"
        appeal.apply_rejection_feedback(conn, cfg, row, now=NOW)
        fb_count = conn.execute("SELECT COUNT(*) FROM rejection_feedback").fetchone()[0]
        assert fb_count == 0, f"AP32 forbids storing feedback for campaign_over, found {fb_count} row(s)"
        assert appeal.campaign_requires_disclosure_feedback(conn, "camp_over_direct") is False

        camp = db.get_campaign(conn, "camp_over_direct")
        assert camp is not None
        assert compliance.check_campaign_for_account(camp, cfg.accounts[0], conn=conn) == []

        # Auto-send gate must refuse even with strong organic evidence on disk
        ev_dir = cfg.appeals_dir / "sub_over_direct"
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "evidence.json").write_text(json.dumps({"evidence": ev}), encoding="utf-8")
        candidate = dict(row)
        candidate["verdict"] = "do_not_appeal"
        candidate["organic_proven"] = 1
        candidate["evidence_dir"] = str(ev_dir)
        candidate["draft"] = "Should never auto-send."
        ok, _why = appeal.can_auto_send(conn, cfg, candidate, now=NOW)
        assert ok is False
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. Full pass through loop.tick with evidence stand-in:
#    nothing drafted or sent, no feedback stored, status shows the reason
# ---------------------------------------------------------------------------
def test_ap32_full_loop_pass_no_draft_no_send_no_feedback_and_status_shows_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path, appeal_settings={"mode": "auto", "record_video": False}, yt_created_at=date(2026, 1, 1))
    conn = db.connect(cfg)
    st = loop.State()
    try:
        # Prior sent appeal removes first-appeal gate so a broken product WOULD draft and send
        _seed_prior_sent_appeal(conn, sent_at=NOW - timedelta(days=2))
        _seed_rejected_submission(
            conn,
            submission_id="sub_over_loop",
            campaign_id="camp_over_loop",
            rejection_note=EXACT_REAL_NOTE,
            reviewed_at=NOW - timedelta(days=1),
        )

        # Seed a ready clip for the same campaign so we can prove no feedback blocked account/campaign
        ready_path = tmp_path / "data" / "clips" / "ready_over_loop.mp4"
        ready_path.parent.mkdir(parents=True, exist_ok=True)
        ready_path.write_bytes(b"mp4-bytes")
        db.save_clip(
            conn,
            ClipRecord(
                id="clip_ready_over_loop",
                campaign_id="camp_over_loop",
                source_sha256="sha_over_loop",
                path=str(ready_path),
                duration_s=24.0,
                originality=["captions"],
                title="Ready Clip",
                caption_text="Ready Clip #ad",
                hashtags=["#ad"],
            ),
            status="ready",
        )

        send_calls: list[dict] = []
        orig_run_stage = appeal.run_stage

        def run_stage_with_standins(c, cf, *, now=None, **_kwargs):
            def tracking_sender(row, draft, files, before_click):
                send_calls.append({"submission_id": row["submission_id"], "draft": draft, "files": files})
                before_click({"case_id": "should_not_send"})
                return {"ok": True, "clicked": True, "case_id": "should_not_send"}

            return orig_run_stage(
                c,
                cf,
                now=now,
                metrics_reader=lambda *_a, **_k: {"views": 22000, "likes": 190, "comments": 14},
                studio_reader=lambda *_a, **_k: _good_studio(),
                all_clips_studio_reader=lambda *_a, **_k: [],
                recorder=lambda *_a, **_k: None,
                sender=tracking_sender,
                outcome_reader=lambda *_a, **_k: {"outcome": "pending"},
                notifier=lambda *_a, **_k: None,
            )

        _quiet_unrelated_stages(conn, st, NOW)
        monkeypatch.setattr(loop, "heavy_job", lambda *_a, **_k: {})
        monkeypatch.setattr(loop, "recheck_stage", lambda *_a, **_k: {})
        monkeypatch.setattr(loop, "submit_stage", lambda *_a, **_k: {})
        monkeypatch.setattr(loop, "post_stage", lambda *_a, **_k: {"posted": 0})
        monkeypatch.setattr(appeal, "run_stage", run_stage_with_standins)

        out = loop.tick(conn, cfg, st, now=NOW, check_updates=False)
        assert out.get("appeal", {}).get("discovered") == 1
        assert int(out.get("appeal", {}).get("sent") or 0) == 0

        # Nothing sent
        assert send_calls == [], f"Expected zero sends for campaign_over, got {send_calls!r}"

        # DB row: campaign_over, do_not_appeal, nothing drafted, nothing sent
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_over_loop'").fetchone())
        assert row["category"] == "campaign_over"
        assert row["verdict"] == "do_not_appeal"
        assert not (row["draft"] or "").strip(), f"Expected no draft for campaign_over, got {row['draft']!r}"
        assert row["sent_at"] is None
        assert row["send_attempted_at"] is None
        assert row["state"] not in ("sending", "sent", "send_uncertain", "won", "lost")

        # No feedback stored against account, campaign, or clip
        fb_rows = conn.execute("SELECT * FROM rejection_feedback").fetchall()
        assert len(fb_rows) == 0, f"Expected 0 rejection_feedback rows, got {[dict(r) for r in fb_rows]!r}"
        assert appeal.campaign_requires_disclosure_feedback(conn, "camp_over_loop") is False
        cands, _stats = loop.scan_clips(conn, cfg.accounts[0], NOW)
        assert "camp_over_loop" in {clip.campaign_id for _fit, clip, _camp in cands}

        # Status (both appeal.status_summary and remote.tick/status.json) shows the reason and no feedback changes
        summary = appeal.status_summary(conn, cfg, now=NOW)
        assert summary["changes"] == []

        remote.tick(conn, cfg, now=NOW, git=lambda *_a, **_k: (0, "", ""))
        status_json = json.loads(remote.status_path(cfg).read_text(encoding="utf-8"))
        assert status_json["appeals"]["changes"] == []

        items = list(status_json["appeals"].get("recent") or []) + list(
            status_json["appeals"].get("pending_review") or []
        )
        matching = [it for it in items if it.get("submission_id") == "sub_over_loop"]
        assert len(matching) >= 1, f"Expected sub_over_loop in status appeals items; got {items!r}"
        item = matching[0]
        assert item["verdict"] == "do_not_appeal"
        assert not (item.get("draft") or "").strip()
        assert _reason_says_clip_broke_no_rule(item.get("reasons") or []), (
            f"Status item must show the AP32 reason that the clip broke no rule; got {item!r}"
        )

        rendered = remote.format_status(status_json, now=NOW)
        assert "change [" not in rendered
    finally:
        st.pool.shutdown(wait=False)
        conn.close()
