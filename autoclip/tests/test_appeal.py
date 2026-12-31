"""Comprehensive tests for ContentRewards appeal workflow (AP1-AP12)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from autoclip import appeal, cli, compliance, db, loop, remote
from autoclip.config import Account, Config
from autoclip.types import Campaign, ClipRecord

NOW = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)


def _make_cfg(tmp_path: Path, settings: dict | None = None) -> Config:
    home = tmp_path / "home"
    cfg = Config(
        home=home,
        accounts=[
            Account(
                id="yt_gaming",
                platform="youtube",
                handle="@ytgamer",
                profile_dir="profiles/yt_gaming",
                niche="gaming",
                active=True,
            ),
            Account(
                id="ig_gaming",
                platform="instagram",
                handle="@iggamer",
                profile_dir="profiles/ig_gaming",
                niche="gaming",
                active=True,
            ),
        ],
        settings=settings or {},
    )
    cfg.ensure_dirs()
    return cfg


def _seed_rejected_submission(
    conn,
    *,
    campaign_id: str = "camp1",
    submission_id: str = "sub1",
    clip_id: str = "clip1",
    account_id: str = "yt_gaming",
    platform: str = "youtube",
    post_url: str = "https://www.youtube.com/shorts/AbCdEf12345",
    caption: str = "Insane clutch moment #ad",
    hashtags: list[str] | None = None,
    brief_text: str = "Post clips from the main channel. Minimum 1000 views.",
    linked_docs_text: str = "",
    org_verified: bool = False,
    rejection_note: str = "Rejected due to low engagement / suspected botted views",
    cr_views: int = 29400,
    cr_likes: int = 80,
    cr_comments: int = 5,
    cr_reviewed_at: str = "2026-12-25T10:00:00+00:00",
    paid_label: bool = False,
):
    doc_url = "https://docs.google.com/document/d/rules123"
    full_brief = brief_text
    if linked_docs_text and doc_url not in full_brief:
        full_brief = f"{brief_text}\nFull rules: {doc_url}"

    camp = Campaign(
        id=campaign_id,
        source="contentrewards",
        url=f"https://contentrewards.com/c/{campaign_id}",
        title="Foltyn Clipping",
        brief_text=full_brief,
        score_factors={"inputs": {"org_verified": org_verified}},
        status="joined",
    )
    db.upsert_campaign(conn, camp)
    if linked_docs_text:
        db.kv_set(
            conn,
            f"rulelinks:{campaign_id}",
            json.dumps({doc_url: {"status": "ok", "text": linked_docs_text, "fetched_at": NOW.isoformat()}}),
        )
    clip_json = {
        "caption": caption,
        "hashtags": hashtags if hashtags is not None else (["#ad"] if "#ad" in caption else []),
        "title": "Insane clutch moment",
        "paid_label": paid_label,
    }
    conn.execute(
        "INSERT INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        (clip_id, campaign_id, f"{clip_id}.mp4", json.dumps(clip_json), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (clip_id, account_id, platform, f"idem-{submission_id}", post_url, "published", "2026-12-20T10:00:00+00:00"),
    )
    post_id = cur.lastrowid
    conn.execute(
        "INSERT INTO submissions(id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at, "
        "cr_views, cr_likes, cr_comments) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            submission_id,
            post_id,
            campaign_id,
            "submitted",
            "rejected",
            rejection_note,
            cr_reviewed_at,
            cr_views,
            cr_likes,
            cr_comments,
        ),
    )
    conn.commit()
    return post_id


GOOD_STUDIO_PAGES = {
    "overview": (
        "Views\n29,400\nWatch time (hours)\n142.5\nSubscribers\n+23\n"
        "Average view duration\n0:18\n71.2%\nStayed to watch\nLikes\n82\nComments\n5\n"
    ),
    "reach": (
        "How viewers found this Short\n"
        "Shorts feed\n95.8%\n"
        "YouTube search\n1.9%\n"
        "Channel pages\n1.1%\n"
        "Direct or unknown\n0.8%\n"
        "External\n0.4%\n"
    ),
    "audience": (
        "Top geographies\nUnited States\n54.2%\nUnited Kingdom\n9.1%\nCanada\n7.4%\n"
    ),
}

BOTTED_STUDIO_PAGES = {
    "overview": "Views\n20,000\nLikes\n1\nComments\n0\n",
    "reach": (
        "How viewers found this Short\n"
        "External\n78.5%\n"
        "Direct or unknown\n15.0%\n"
        "Shorts feed\n6.5%\n"
    ),
    "audience": "Top geographies\nUnited States\n5.0%\n",
}


# ---------------------------------------------------------------------------
# AP1 / Fault B: Default mode is auto; unknown mode -> ask; first appeal still shown first
# ---------------------------------------------------------------------------
def test_default_mode_is_auto_unknown_is_ask_and_first_appeal_never_auto_sends(tmp_path):
    cfg = _make_cfg(tmp_path)
    assert appeal.get_settings(cfg).mode == "auto"

    # Present but unknown mode value falls back to "ask"
    for bad in ("bogus", "", "enabled", 123):
        cfg_bad = _make_cfg(tmp_path, settings={"appeals": {"mode": bad}})
        assert appeal.get_settings(cfg_bad).mode == "ask"

    # Explicit None or absent key defaults to "auto"
    assert appeal.get_settings(_make_cfg(tmp_path, settings={"appeals": {}})).mode == "auto"
    assert appeal.get_settings(_make_cfg(tmp_path, settings={"appeals": {"mode": None}})).mode == "auto"

    conn = db.connect(cfg)
    _seed_rejected_submission(conn)

    called_sender = []
    res = appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        sender=lambda *a, **k: called_sender.append(True) or {"ok": True},
        notifier=lambda *a, **k: None,
    )
    assert res["mode"] == "auto"
    assert res["discovered"] == 1
    assert res["sent"] == 0  # Very first appeal ever is still shown first!
    assert called_sender == []

    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub1'").fetchone())
    assert row["verdict"] == "strong"
    assert row["state"] == "needs_review"


def test_ask_mode_never_clicks_send_even_after_first_appeal(tmp_path):
    cfg = _make_cfg(tmp_path, settings={"appeals": {"mode": "ask"}})
    conn = db.connect(cfg)
    _seed_rejected_submission(conn, campaign_id="camp0", submission_id="sub0", clip_id="clip0")
    appeal.run_stage(
        conn,
        cfg,
        now=NOW - timedelta(days=2),
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    appeal.send_appeal(
        conn,
        cfg,
        "sub0",
        now=NOW - timedelta(days=2),
        sender=lambda ctx, draft, files, before_click: (before_click({}), {"ok": True, "clicked": True})[1],
    )
    _seed_rejected_submission(conn, campaign_id="camp2", submission_id="sub2", clip_id="clip2", post_url="https://www.youtube.com/shorts/AskMode1234")
    called = []
    res = appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        sender=lambda *a, **k: called.append(True) or {"ok": True},
        notifier=lambda *a, **k: None,
    )
    assert res["sent"] == 0
    assert called == []


def test_mode_off_does_nothing(tmp_path):
    cfg = _make_cfg(tmp_path, settings={"appeals": {"mode": "off"}})
    conn = db.connect(cfg)
    _seed_rejected_submission(conn)
    res = appeal.run_stage(conn, cfg, now=NOW)
    assert res["mode"] == "off"
    assert res["discovered"] == 0
    assert conn.execute("SELECT COUNT(*) FROM appeals").fetchone()[0] == 0


def test_auto_mode_first_appeal_gate_and_daily_limit(tmp_path):
    cfg = _make_cfg(tmp_path, settings={"appeals": {"mode": "auto", "about": "Edited manually in Premiere Pro."}})
    conn = db.connect(cfg)
    _seed_rejected_submission(conn, submission_id="sub1", clip_id="clip1")
    appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    row1 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub1'").fetchone())
    ok, reason = appeal.can_auto_send(conn, cfg, row1, now=NOW)
    assert not ok
    assert "first" in reason.lower()

    # Owner manually sends the first appeal on day 0
    send_res = appeal.send_appeal(
        conn,
        cfg,
        "sub1",
        now=NOW,
        sender=lambda ctx, draft, files, before_click: (before_click({"case_id": "c1"}), {"ok": True, "clicked": True})[1],
    )
    assert send_res["ok"]

    # Same day: daily limit of 1 blocks a second auto-send
    _seed_rejected_submission(
        conn,
        campaign_id="camp2",
        submission_id="sub2",
        clip_id="clip2",
        post_url="https://www.youtube.com/shorts/ZyXwVu98765",
    )
    res_same_day = appeal.run_stage(
        conn,
        cfg,
        now=NOW + timedelta(hours=2),
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        sender=lambda ctx, draft, files, before_click: (before_click({"case_id": "c2"}), {"ok": True, "clicked": True})[1],
        notifier=lambda *a, **k: None,
    )
    assert res_same_day["sent"] == 0

    # Next day (> 24h later): auto-send succeeds!
    res_next_day = appeal.run_stage(
        conn,
        cfg,
        now=NOW + timedelta(hours=25),
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        sender=lambda ctx, draft, files, before_click: (before_click({"case_id": "c2"}), {"ok": True, "clicked": True})[1],
        notifier=lambda *a, **k: None,
    )
    assert res_next_day["sent"] == 1
    row2 = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub2'").fetchone())
    assert row2["state"] == "sent"
    assert "Edited manually in Premiere Pro." in (row2["draft"] or "")


def test_expired_past_30_day_deadline_never_sends(tmp_path):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)
    old_review = (NOW - timedelta(days=35)).isoformat()
    _seed_rejected_submission(conn, submission_id="sub_old", clip_id="clip_old", cr_reviewed_at=old_review)
    appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_old'").fetchone())
    assert row["state"] == "expired"
    res = appeal.send_appeal(conn, cfg, "sub_old", now=NOW, sender=lambda *a, **k: {"ok": True})
    assert not res["ok"]
    assert "deadline" in res["error"].lower()


# ---------------------------------------------------------------------------
# AP2: Write-before-click and strictly one appeal per submission
# ---------------------------------------------------------------------------
def test_write_before_click_and_crash_leaves_send_uncertain_blocking_retry(tmp_path):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)
    _seed_rejected_submission(conn)
    appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )

    observed = []

    def crashing_sender(ctx, draft, files, before_click):
        before_click({"reviewer": "Sam"})
        r = conn.execute("SELECT state, send_attempted_at FROM appeals WHERE submission_id='sub1'").fetchone()
        observed.append((r["state"], r["send_attempted_at"]))
        raise RuntimeError("browser crashed right after click")

    res = appeal.send_appeal(conn, cfg, "sub1", now=NOW, sender=crashing_sender)
    assert not res["ok"]
    assert observed and observed[0][0] == "sending" and observed[0][1] is not None

    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub1'").fetchone())
    assert row["state"] == "send_uncertain"

    # Second send attempt MUST be refused
    res2 = appeal.send_appeal(conn, cfg, "sub1", now=NOW, sender=lambda *a, **k: {"ok": True})
    assert not res2["ok"]
    assert "already" in res2["error"].lower() or "uncertain" in res2["error"].lower()


# ---------------------------------------------------------------------------
# AP3: Verified-organization protection
# ---------------------------------------------------------------------------
def test_verified_org_blocks_auto_send(tmp_path):
    cfg = _make_cfg(tmp_path, settings={"appeals": {"mode": "auto", "about": "Edited manually."}})
    conn = db.connect(cfg)
    # Seed a prior sent appeal on an earlier day so first-ever and daily gates pass
    _seed_rejected_submission(conn, campaign_id="camp0", submission_id="sub0", clip_id="clip0")
    appeal.run_stage(
        conn,
        cfg,
        now=NOW - timedelta(days=2),
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    appeal.send_appeal(
        conn,
        cfg,
        "sub0",
        now=NOW - timedelta(days=2),
        sender=lambda ctx, draft, files, before_click: (before_click({}), {"ok": True, "clicked": True})[1],
    )

    _seed_rejected_submission(
        conn,
        campaign_id="camp_v",
        submission_id="sub_v",
        clip_id="clip_v",
        post_url="https://www.youtube.com/shorts/VerIfIeD001",
        org_verified=True,
    )
    sent_calls = []
    appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        sender=lambda *a, **k: sent_calls.append(True) or {"ok": True},
        notifier=lambda *a, **k: None,
    )
    assert sent_calls == []
    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_v'").fetchone())
    assert row["org_verified"] == 1
    assert row["state"] == "needs_review"
    ok, reason = appeal.can_auto_send(conn, cfg, row, now=NOW)
    assert not ok
    assert "verified" in reason.lower()


# ---------------------------------------------------------------------------
# AP4: Studio analytics parsing & missing data never read as good
# ---------------------------------------------------------------------------
def test_engagement_verdict_requires_organic_studio_proof_and_missing_data_never_good(tmp_path):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)
    _seed_rejected_submission(conn, submission_id="sub_missing", clip_id="clip_m")
    appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: {},
        notifier=lambda *a, **k: None,
    )
    row_m = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_missing'").fetchone())
    assert row_m["verdict"] == "weak"  # Missing data is NEVER read as strong/good

    _seed_rejected_submission(
        conn,
        campaign_id="camp_bot",
        submission_id="sub_bot",
        clip_id="clip_b",
        post_url="https://www.youtube.com/shorts/BotTeD12345",
    )
    appeal.run_stage(
        conn,
        cfg,
        now=NOW + timedelta(hours=2),
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(BOTTED_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    row_b = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_bot'").fetchone())
    assert row_b["verdict"] == "do_not_appeal"


# ---------------------------------------------------------------------------
# AP5: Missing paid-promotion disclosure rule & risk
# ---------------------------------------------------------------------------
def test_missing_disclosure_rejected_is_do_not_appeal_and_risk_on_other_rejections(tmp_path):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)

    # Case A: rejected for disclosure, clip has no #ad or paid_label -> do_not_appeal even when brief silent
    _seed_rejected_submission(
        conn,
        campaign_id="camp_disc",
        submission_id="sub_disc",
        clip_id="clip_disc",
        caption="Crazy gaming moment",
        hashtags=[],
        brief_text="Post clips of gameplay.",
        rejection_note="Missing paid promotion disclosure (#ad required)",
    )
    appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    row_d = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_disc'").fetchone())
    assert row_d["category"] == "disclosure"
    assert row_d["verdict"] == "do_not_appeal"
    assert appeal.campaign_requires_disclosure_feedback(conn, "camp_disc")

    # Case B: rejected for engagement, clip has no #ad -> missing disclosure listed as risk
    _seed_rejected_submission(
        conn,
        campaign_id="camp_eng2",
        submission_id="sub_eng2",
        clip_id="clip_eng2",
        post_url="https://www.youtube.com/shorts/NoAdEng1234",
        caption="Crazy gaming moment without tag",
        hashtags=[],
        rejection_note="Low engagement / botted views",
    )
    appeal.run_stage(
        conn,
        cfg,
        now=NOW + timedelta(hours=2),
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    row_e = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_eng2'").fetchone())
    reasons = json.loads(row_e["reasons_json"] or "[]")
    assert any("RISK:" in r and "disclosure" in r.lower() for r in reasons)
    ev_disk = json.loads((Path(row_e["evidence_dir"]) / "evidence.json").read_text(encoding="utf-8"))
    assert ev_disk["verdict"]["disclosed"] is False


# ---------------------------------------------------------------------------
# AP6: Rule not on campaign page (linked doc only)
# ---------------------------------------------------------------------------
def test_rule_only_in_linked_doc_detected_as_rule_not_on_campaign_page(tmp_path):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)
    _seed_rejected_submission(
        conn,
        campaign_id="camp_doc",
        submission_id="sub_doc",
        clip_id="clip_doc",
        brief_text="Clip the best moments and upload to Shorts.",
        linked_docs_text="All clips must reach a minimum 3% engagement rate to be approved.",
        rejection_note="Rejected for low engagement under 3%",
        cr_views=29400,
        cr_likes=80,
        cr_comments=5,
    )
    appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_doc'").fetchone())
    assert row["verdict"] == "rule_not_on_campaign_page"
    assert "campaign page" in (row["draft"] or "").lower()


# ---------------------------------------------------------------------------
# AP7 & AP8: Draft <= 1200 chars, no em dash, measured numbers, 1-5 files + PDF
# ---------------------------------------------------------------------------
def test_draft_limits_no_em_dash_and_pdf_evidence(tmp_path):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)
    _seed_rejected_submission(conn)
    appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub1'").fetchone())
    draft = row["draft"] or ""
    assert 50 <= len(draft) <= 1200
    assert "\u2014" not in draft
    assert "95.8%" in draft
    assert "29,400" in draft
    files = json.loads(row["files_json"] or "[]")
    assert 1 <= len(files) <= 5
    pdfs = [Path(f["path"]) for f in files if f["path"].endswith(".pdf")]
    assert len(pdfs) == 1
    assert pdfs[0].exists() and pdfs[0].read_bytes().startswith(b"%PDF-")


# ---------------------------------------------------------------------------
# AP9: Outcome tracking
# ---------------------------------------------------------------------------
def test_outcome_tracking_marks_won_when_cr_status_flips_approved(tmp_path):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)
    _seed_rejected_submission(conn)
    appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    appeal.send_appeal(
        conn,
        cfg,
        "sub1",
        now=NOW,
        sender=lambda ctx, draft, files, before_click: (before_click({"case_id": "win1"}), {"ok": True, "clicked": True})[1],
    )
    conn.execute("UPDATE submissions SET cr_status='approved' WHERE id='sub1'")
    conn.commit()
    out = appeal.follow_outcomes(conn, cfg, now=NOW + timedelta(days=2))
    assert out["won"] == 1
    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub1'").fetchone())
    assert row["state"] == "won"
    assert row["outcome"] == "won"


# ---------------------------------------------------------------------------
# AP10: Feedback loops into caption, compliance, and remote status
# ---------------------------------------------------------------------------
def test_feedback_hooks_caption_compliance_and_remote(tmp_path):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)

    # 1. Disclosure feedback -> records feedback row & kv note; _post_text does NOT inject #ad (Fault F)
    _seed_rejected_submission(
        conn,
        campaign_id="camp_fb",
        submission_id="sub_fb1",
        clip_id="clip_fb1",
        caption="No tag",
        hashtags=[],
        rejection_note="Missing #ad disclosure",
    )
    appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    assert appeal.campaign_requires_disclosure_feedback(conn, "camp_fb")
    fb_rows = conn.execute("SELECT * FROM rejection_feedback WHERE campaign_id='camp_fb'").fetchall()
    assert len(fb_rows) >= 1
    camp = db.get_campaign(conn, "camp_fb")
    clip_rec = ClipRecord(
        id="clip_new",
        campaign_id="camp_fb",
        source_sha256="deadbeef",
        path="clip_new.mp4",
        title="Wild play",
        caption_text="Wild play",
        hashtags=["#gaming"],
    )
    caption, tags, _title = loop._post_text(conn, clip_rec, camp, "youtube", niche="gaming", exact=None)
    assert "#ad" in caption.lower()  # DL1: every paid clip carries the label

    # 2. Follower minimum rejection feedback -> blocks account on that campaign
    db.kv_set(conn, "account_followers:yt_gaming", "450")
    _seed_rejected_submission(
        conn,
        campaign_id="camp_foll",
        submission_id="sub_foll",
        clip_id="clip_foll",
        account_id="yt_gaming",
        post_url="https://www.youtube.com/shorts/FolLoW12345",
        brief_text="Minimum 10,000 followers required to participate.",
        rejection_note="Account does not meet minimum 10,000 followers requirement",
    )
    appeal.run_stage(
        conn,
        cfg,
        now=NOW + timedelta(hours=2),
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    assert appeal.account_follower_blocked_feedback(conn, "camp_foll", "yt_gaming") is not None
    camp_foll = db.get_campaign(conn, "camp_foll")
    reasons = compliance.check_campaign_for_account(camp_foll, cfg.accounts[0], follower_count=20000, conn=conn)
    assert any("follower" in r.lower() for r in reasons)

    # 3. Remote status summary renders cleanly without em dashes
    summary = appeal.status_summary(conn, cfg, NOW + timedelta(hours=2))
    assert summary["total"] == 2
    formatted = remote.format_status({"time": NOW.isoformat(), "appeals": summary}, now=NOW)
    assert "appeals (" in formatted
    assert "\u2014" not in formatted


# ---------------------------------------------------------------------------
# AP11: CLI commands + skip action
# ---------------------------------------------------------------------------
def test_cli_appeal_commands_and_skip(tmp_path):
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)
    _seed_rejected_submission(conn)
    appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    parser = cli.build_parser()
    for argv in [
        ["appeal", "list"],
        ["appeal", "show", "sub1"],
        ["appeal", "send", "sub1"],
        ["appeal", "skip", "sub1"],
        ["appeal", "run"],
    ]:
        ns = parser.parse_args(argv)
        assert ns.cmd == "appeal"

    skip_res = appeal.skip_appeal(conn, cfg, "sub1", reason="owner skipped", now=NOW)
    assert skip_res["ok"]
    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub1'").fetchone())
    assert row["state"] == "skipped"


# ---------------------------------------------------------------------------
# Real Foltyn Studio fixture parsing (read-only)
# ---------------------------------------------------------------------------
def test_parse_real_foltyn_studio_fixture():
    fixture = Path(r"D:\appeal-foltyn\yt_gaming_studio.json")
    if not fixture.exists():
        pytest.skip("Foltyn snapshot fixture not present on this machine")
    gs = json.loads(fixture.read_text(encoding="utf-8"))
    pages: dict[str, str] = {}
    for k, v in (gs.get("pages") or {}).items():
        txt = (v.get("text") or v.get("body") or "") if isinstance(v, dict) else str(v)
        if "overview" in k:
            pages["overview"] = txt
        elif "engagement" in k or "reach" in k:
            pages["engagement"] = pages.get("engagement", "") + "\n" + txt
        elif "audience" in k:
            pages["audience"] = txt
    parsed = appeal.parse_yt_studio_bundle(pages)
    assert parsed.get("views", 0) > 1000
    assert parsed["organic_share_pct"] >= 60.0
    assert parsed["external_plus_direct_pct"] < 35.0


# ---------------------------------------------------------------------------
# Review Faults A, C, D, E: real readers, retries, pre-post guard, PDF,
# blank-frame check, rule_not_on_campaign_page auto-send, handed caption &
# adlabel kv, honest attachments, whole-block shortening
# ---------------------------------------------------------------------------
def test_fault_c_rule_not_on_campaign_page_auto_sends_only_with_real_organic_proof(tmp_path):
    cfg = _make_cfg(tmp_path, settings={"appeals": {"mode": "auto"}})
    conn = db.connect(cfg)
    # Seed a prior sent appeal 2 days ago so first-ever gate is satisfied
    _seed_rejected_submission(conn, campaign_id="camp0", submission_id="sub0", clip_id="clip0")
    appeal.run_stage(
        conn,
        cfg,
        now=NOW - timedelta(days=2),
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        notifier=lambda *a, **k: None,
    )
    appeal.send_appeal(
        conn,
        cfg,
        "sub0",
        now=NOW - timedelta(days=2),
        sender=lambda ctx, draft, files, before_click: (before_click({}), {"ok": True, "clicked": True})[1],
    )

    # Case 1: rule_not_on_campaign_page WITHOUT organic Studio proof -> must NOT auto-send
    _seed_rejected_submission(
        conn,
        campaign_id="camp_doc_no_studio",
        submission_id="sub_doc_no",
        clip_id="clip_doc_no",
        post_url="https://www.youtube.com/shorts/NoOrgDoc001",
        brief_text="Clip the best moments.",
        linked_docs_text="Minimum 3% engagement rate required.",
        rejection_note="Low engagement under 3%",
        cr_views=29400,
        cr_likes=80,
        cr_comments=5,
    )
    appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: {},
        sender=lambda *a, **k: {"ok": True, "clicked": True},
        notifier=lambda *a, **k: None,
    )
    r_no = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_doc_no'").fetchone())
    assert r_no["verdict"] == "rule_not_on_campaign_page"
    assert r_no["organic_proven"] == 0
    ok_no, _ = appeal.can_auto_send(conn, cfg, r_no, now=NOW)
    assert not ok_no

    # Case 2: rule_not_on_campaign_page WITH real Studio organic proof -> MAY auto-send!
    _seed_rejected_submission(
        conn,
        campaign_id="camp_doc_org",
        submission_id="sub_doc_org",
        clip_id="clip_doc_org",
        post_url="https://www.youtube.com/shorts/OrgDoc00002",
        brief_text="Clip the best moments.",
        linked_docs_text="Minimum 3% engagement rate required.",
        rejection_note="Low engagement under 3%",
        cr_views=29400,
        cr_likes=80,
        cr_comments=5,
    )
    sent_ids = []
    res = appeal.run_stage(
        conn,
        cfg,
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
        sender=lambda ctx, draft, files, before_click: (
            sent_ids.append(ctx["submission_id"]),
            before_click({"case_id": "doc_org"}),
            {"ok": True, "clicked": True},
        )[2],
        notifier=lambda *a, **k: None,
    )
    assert res["sent"] == 1
    assert sent_ids == ["sub_doc_org"]
    r_yes = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_doc_org'").fetchone())
    assert r_yes["verdict"] == "rule_not_on_campaign_page"
    assert r_yes["organic_proven"] == 1
    assert r_yes["state"] == "sent"


def test_fault_d_handed_caption_adlabel_kv_and_honest_attachments(tmp_path):
    from autoclip import exactcaption, post as post_mod

    cfg = _make_cfg(tmp_path, settings={"appeals": {"mode": "ask"}})
    conn = db.connect(cfg)

    # 1. Stored caption has NO #ad, but handed_text:<idem_key> has #ad -> disclosed!
    _seed_rejected_submission(
        conn,
        campaign_id="camp_h1",
        submission_id="sub_h1",
        clip_id="clip_h1",
        caption="Plain stored caption",
        hashtags=[],
        rejection_note="Missing paid promotion disclosure (#ad)",
    )
    db.kv_set(conn, f"{post_mod.HANDED_PREFIX}idem-sub_h1", json.dumps(["Actually handed with #ad", "Handed Title"]))
    appeal.discover_rejections(conn, cfg, now=NOW)
    g1 = appeal.gather_evidence(
        conn,
        cfg,
        "sub_h1",
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
    )
    ev1 = json.loads((Path(g1["evidence_dir"]) / "evidence.json").read_text(encoding="utf-8"))
    assert ev1["evidence"]["clip"]["caption_source"] == "handed_text"
    assert ev1["verdict"]["disclosed"] is True
    assert g1["verdict"] == "strong"

    # 2. Stored caption has NO #ad, no handed_text, exactcaption has #ad -> disclosed!
    _seed_rejected_submission(
        conn,
        campaign_id="camp_h2",
        submission_id="sub_h2",
        clip_id="clip_h2",
        post_url="https://www.youtube.com/shorts/ExactCap002",
        caption="Plain stored caption",
        hashtags=[],
        rejection_note="Missing paid promotion disclosure (#ad)",
    )
    db.kv_set(conn, f"{exactcaption.KEY_PREFIX}clip_h2", json.dumps(["Exact caption #ad", "Exact Title"]))
    appeal.discover_rejections(conn, cfg, now=NOW)
    g2 = appeal.gather_evidence(
        conn,
        cfg,
        "sub_h2",
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
    )
    ev2 = json.loads((Path(g2["evidence_dir"]) / "evidence.json").read_text(encoding="utf-8"))
    assert ev2["evidence"]["clip"]["caption_source"] == "exact_caption"
    assert ev2["verdict"]["disclosed"] is True

    # 3. No #ad in any caption, but kv adlabel:youtube:<idem_key> == "confirmed" -> paid_label=True!
    _seed_rejected_submission(
        conn,
        campaign_id="camp_h3",
        submission_id="sub_h3",
        clip_id="clip_h3",
        post_url="https://www.youtube.com/shorts/AdLabel0003",
        caption="Plain caption without tag",
        hashtags=[],
        rejection_note="Missing paid promotion disclosure",
    )
    db.kv_set(conn, "adlabel:youtube:idem-sub_h3", "confirmed")
    appeal.discover_rejections(conn, cfg, now=NOW)
    g3 = appeal.gather_evidence(
        conn,
        cfg,
        "sub_h3",
        now=NOW,
        studio_reader=lambda *a, **k: appeal.parse_yt_studio_bundle(GOOD_STUDIO_PAGES),
    )
    ev3 = json.loads((Path(g3["evidence_dir"]) / "evidence.json").read_text(encoding="utf-8"))
    assert ev3["evidence"]["clip"]["paid_label"] is True
    assert ev3["verdict"]["disclosed"] is True
    assert g3["verdict"] == "strong"

    # 4. Honest attachments & no human-made claim: empty upload_files -> must NOT say anything is attached
    ev_no_files = {
        "submission": {"category": "engagement", "campaign_title": "Test Campaign", "rejection_note": "Low engagement"},
        "public_metrics": {"views": 29400, "likes": 80, "comments": 5},
        "studio_analytics": {"organic_share_pct": 95.8, "views": 29400},
        "clip": {},
        "upload_files": [],
    }
    draft_none = appeal.draft_appeal(ev_no_files, {"verdict": "strong", "reasons": []}, about="")
    assert "attached" not in draft_none.lower()
    assert "recording" not in draft_none.lower()
    assert "by hand" not in draft_none.lower()
    assert "manually" not in draft_none.lower()

    # Only PDF + 1 shot attached (no recording) -> mentions exact filenames, never mentions recording!
    ev_pdf_only = dict(ev_no_files)
    ev_pdf_only["upload_files"] = [
        {"kind": "studio_pdf", "path": "/tmp/studio_all_clips.pdf", "bytes": 1234},
        {"kind": "screenshot", "path": "/tmp/clip_01_reach.png", "bytes": 456},
    ]
    draft_pdf = appeal.draft_appeal(ev_pdf_only, {"verdict": "strong", "reasons": []}, about="")
    assert "studio_all_clips.pdf" in draft_pdf
    assert "clip_01_reach.png" in draft_pdf
    assert "recording" not in draft_pdf.lower()


def test_fault_e_draft_drops_whole_blocks_never_truncates_mid_sentence():
    long_note = " ".join(["Engagement rate below threshold on this clip."] * 18)
    long_about = "Official creator account note: " + ("steady gaming channel " * 7).strip() + "."
    ev = {
        "submission": {
            "category": "engagement",
            "campaign_title": "Foltyn Clipping",
            "rejection_note": long_note,
        },
        "public_metrics": {"views": 29400, "likes": 80, "comments": 5},
        "studio_analytics": {
            "views": 29400,
            "engaged_views": 14700,
            "stayed_to_watch_pct": 77.7,
            "avg_view_duration_s": 28,
            "organic_share_pct": 97.2,
            "traffic_sources": {"shorts_feed": 97.2, "youtube_search": 2.4},
            "t1_share_pct": 63.6,
        },
        "clip": {},
        "upload_files": [{"kind": "studio_pdf", "path": "/tmp/studio_all_clips.pdf", "bytes": 2000}],
    }
    draft = appeal.draft_appeal(ev, {"verdict": "strong", "reasons": []}, about=long_about)
    assert appeal.DRAFT_MAX_CHARS == 500
    assert len(draft) <= 500
    assert "..." not in draft
    assert long_about in draft
    assert draft.endswith(".")


def test_fault_a_blank_image_check_pdf_quality_and_reader_retries(tmp_path, monkeypatch):
    from PIL import Image, ImageDraw
    from autoclip import appealread

    # 1. Blank image check rejects flat white / grey and accepts varied image
    blank_p = tmp_path / "blank.png"
    Image.new("RGB", (400, 240), (248, 248, 248)).save(blank_p)
    is_b, _ = appealread.is_blank_image(blank_p)
    assert is_b is True

    real_p = tmp_path / "real.png"
    im = Image.new("RGB", (400, 240), (255, 255, 255))
    dr = ImageDraw.Draw(im)
    for x in range(20, 380, 18):
        dr.rectangle([(x, 40), (x + 10, 210)], fill=(30, 90, 200))
    im.save(real_p)
    is_b2, _ = appealread.is_blank_image(real_p)
    assert is_b2 is False

    # 2. take_non_blank_screenshot retries past blank frames and returns non-blank image
    blank_bytes = blank_p.read_bytes()
    real_bytes = real_p.read_bytes()

    class _FakePage:
        def __init__(self):
            self.calls = 0

        def screenshot(self, type="png"):
            self.calls += 1
            return blank_bytes if self.calls < 2 else real_bytes

    fp = _FakePage()
    got = appealread.take_non_blank_screenshot(fp, tmp_path / "shot.png", retries=3, wait_s=0.01)
    assert got is not None and got.is_file() and fp.calls == 2

    # 3. Rich PDF includes failed clip note (never omits silently) and honours tight byte cap
    pdf_out = appealread.build_rich_studio_pdf(
        tmp_path / "multi.pdf",
        [
            {
                "campaign_title": "Foltyn",
                "account_id": "yt_gaming",
                "title": "Good Short",
                "post_url": "https://youtube.com/shorts/AbCdEf12345",
                "posted_at": "2026-12-20T10:00:00+00:00",
                "views": 29400,
                "screenshots": [str(real_p)],
            },
            {
                "campaign_title": "Foltyn",
                "account_id": "yt_gaming",
                "title": "Unreadable Short",
                "post_url": "https://youtube.com/shorts/FailId12345",
                "posted_at": "2026-12-21T10:00:00+00:00",
                "read_error": "timeout loading Studio",
                "screenshots": [],
            },
        ],
        max_bytes=500_000,
    )
    assert pdf_out.is_file() and pdf_out.read_bytes().startswith(b"%PDF-")
    assert pdf_out.stat().st_size <= 500_000
    assert pdf_out.read_bytes().count(b"/Type /Page") >= 3  # summary + clip 1 + clip 2

    # 4. Pre-post 15-minute guard defers without burning error retries
    cfg = _make_cfg(tmp_path)
    conn = db.connect(cfg)
    _seed_rejected_submission(conn, submission_id="sub_def", clip_id="clip_def")
    monkeypatch.setattr(
        appealread.pacing,
        "explain_next_slot",
        lambda c, cf, aid, nw: (NOW + timedelta(minutes=8), "scheduled"),
    )
    due, slot, why = appealread.post_due_within(conn, cfg, "yt_gaming", NOW)
    assert due is True and slot is not None and "15m" in why

    # 5. Reader failure leaves pending_evidence for tries 1..2, then needs_review on try 3 with reason
    def _failing_reader(ctx, d):
        raise appealread.AppealReadError("wrong_channel", "expected UC_GOOD, got UC_WRONG")

    for expected_try, expected_state in [(1, "pending_evidence"), (2, "pending_evidence"), (3, "needs_review")]:
        appeal.run_stage(
            conn,
            cfg,
            now=NOW,
            studio_reader=_failing_reader,
            notifier=lambda *a, **k: None,
        )
        ar = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_def'").fetchone())
        assert ar["evidence_tries"] == expected_try
        assert ar["state"] == expected_state
        assert "wrong_channel" in (ar["last_error"] or "")

    # 6. Instagram dashboard parser keeps missing fields missing (never guesses 0)
    ig = appealread.parse_instagram_dashboard_text("Professional dashboard\nAccounts reached\n12.4K\nViews\n18,500\n")
    assert ig["accounts_reached"] == 12400
    assert ig["account_views"] == 18500 and "views" not in ig
    assert "account_likes" not in ig and "likes" in ig["missing_fields"]
    assert "account_comments" not in ig and "comments" in ig["missing_fields"]

    # 7. Support outcome text parser classifies won / lost / pending with decision text
    won = appealread.parse_support_outcome_text("Content Rewards Support\nYour appeal approved and rejection overturned.")
    assert won["outcome"] == "won" and "overturned" in won["reason"].lower()
    lost = appealread.parse_support_outcome_text("Content Rewards Support\nAppeal denied. The original rejection stands.")
    assert lost["outcome"] == "lost" and "denied" in lost["reason"].lower()
    pend = appealread.parse_support_outcome_text("Content Rewards Support\nCase under review.")
    assert pend["outcome"] == "pending"

    # 8. YouTube video ID extraction ignores numeric SQLite post IDs and DB collector keeps only published posts
    assert appealread._extract_yt_video_id("164", None) == ""
    assert appealread._extract_yt_video_id(164, "https://www.youtube.com/shorts/pjc9lsPiOYw") == "pjc9lsPiOYw"
    assert appealread._extract_yt_video_id("pjc9lsPiOYw", None) == "pjc9lsPiOYw"
    # Insert an unpublished post row on the same campaign/account; collector must skip it
    conn.execute(
        "INSERT INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        ("clip_unpub", "camp1", "clip_unpub.mp4", json.dumps({"title": "Failed upload"}), "ready"),
    )
    conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        ("clip_unpub", "yt_gaming", "youtube", "idem-unpub", None, "failed_safe", NOW.isoformat()),
    )
    conn.commit()
    collected = appeal._collect_campaign_clips_from_db(conn, "camp1", "yt_gaming", "Foltyn Clipping")
    assert all(c["post_url"] for c in collected)
    assert len(collected) == 1
