"""Independent blind rule tests for AP36 (required attachments) and AP37 (draft revision and attempted text)."""
from __future__ import annotations

import json
import random
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from autoclip import appeal, appbridge, db
from autoclip.config import Config, load as load_cfg
from autoclip.types import Campaign
from appeal_site_kit import LocalAppealSite, SupportCase, patch_appeal_browser


@pytest.fixture(autouse=True)
def guards():
    """Real headless Chromium needs subprocess and loopback sockets."""
    yield


NOW = datetime(2026, 12, 28, 3, 50, 0, tzinfo=timezone.utc)


def _setup_home(tmp_path: Path) -> Config:
    home = tmp_path / "home"
    data_dir = tmp_path / "data"
    cr_prof = home / "profiles" / "marketplace_contentrewards"
    yt_prof = home / "profiles" / "yt_df"
    for d in (home, data_dir, cr_prof, yt_prof):
        d.mkdir(parents=True, exist_ok=True)
    yaml_data = {
        "accounts": [
            {
                "id": "yt_df",
                "platform": "youtube",
                "handle": "@ytdf",
                "channel_id": "UCdf1234567890abcdef",
                "niche": "gaming",
                "active": True,
                "posting": True,
            }
        ],
        "data_dir": str(data_dir),
        "settings": {
            "llm": "gemini",
            "appeals": {"mode": "auto", "record_video": False},
            "marketplace_profile_dir": str(cr_prof),
        },
    }
    (home / "accounts.yaml").write_text(yaml.safe_dump(yaml_data, sort_keys=False), encoding="utf-8")
    cfg = load_cfg(home)
    cfg.ensure_dirs()
    return cfg


def _seed_prior_sent(conn: sqlite3.Connection) -> None:
    ts = (NOW - timedelta(days=5)).isoformat()
    conn.execute(
        "INSERT INTO appeals(submission_id, campaign_id, account_id, platform, category, state, verdict, "
        "organic_proven, sent_at, send_attempted_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        ("sub_prior_df", "camp_prior", "yt_df", "youtube", "engagement", "sent", "strong", 1, ts, ts, ts, ts),
    )
    conn.commit()


def _seed_appeal_with_files(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    sub_id: str,
    cr_sub_id: str = "36370001-1111-2222-3333-444455556666",
    file_names: list[str] | None = None,
    raw_files_json: str | None = None,
    draft: str = "Organic Shorts views at 94.2%. Proof attached.",
    draft_revision: int = 0,
    state: str = "ready",
) -> list[Path]:
    camp = Campaign(
        id="camp_df",
        source="contentrewards",
        url="https://contentrewards.com/c/camp_df",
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
        (clip_id, "camp_df", f"{clip_id}.mp4", json.dumps({"caption": "Clutch #ad", "title": "Clutch"}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (clip_id, "yt_df", "youtube", f"idem-{sub_id}", f"https://www.youtube.com/shorts/DF{sub_id[-8:]:0<8}", "published", (NOW - timedelta(days=5)).isoformat()),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (sub_id, cr_sub_id, post_id, "camp_df", "submitted", "rejected", "Suspected botted views", (NOW - timedelta(days=2)).isoformat()),
    )
    ev_dir = cfg.appeals_dir / sub_id
    ev_dir.mkdir(parents=True, exist_ok=True)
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
    paths: list[Path] = []
    entries: list[dict[str, Any]] = []
    for name in (file_names if file_names is not None else ["studio_proof.pdf", "overview.png"]):
        fp = ev_dir / name
        if name.endswith(".pdf"):
            fp.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
            mime = "application/pdf"
            kind = "studio_pdf"
        else:
            fp.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
            mime = "image/png"
            kind = "screenshot"
        paths.append(fp)
        entries.append({"kind": kind, "path": str(fp), "size_bytes": fp.stat().st_size, "mime": mime})

    files_json_val = raw_files_json if raw_files_json is not None else json.dumps(entries)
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
            "camp_df",
            "yt_df",
            "youtube",
            "Clutch Highlight",
            "Suspected botted views",
            "engagement",
            (NOW - timedelta(days=2)).isoformat(),
            (NOW + timedelta(days=28)).isoformat(),
            0,
            state,
            "strong",
            json.dumps(["Studio shows 94.2% organic traffic."]),
            draft,
            draft_revision,
            str(ev_dir),
            files_json_val,
            1,
            (NOW - timedelta(days=2)).isoformat(),
            (NOW - timedelta(days=2)).isoformat(),
        ),
    )
    conn.commit()
    return paths


# ---------------------------------------------------------------------------
# AP36: Missing attachments, unreadable files_json, and vanishing file before upload
# ---------------------------------------------------------------------------
def test_ap36_missing_files_refuse_before_browser_and_report_missing_basenames(tmp_path: Path) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        paths = _seed_appeal_with_files(
            conn,
            cfg,
            sub_id="sub_miss",
            file_names=["studio_proof.pdf", "overview.png", "reach.png"],
        )
        # Delete two of the three listed files
        paths[1].unlink()
        paths[2].unlink()

        # Local bridge must report can_send=False
        shown = appbridge.verb_appeal_show(cfg, appeal_id="sub_miss", now=NOW)
        assert shown["ok"] is True
        assert shown["appeal"]["can_send"] is False

        listed = appbridge.verb_appeals_list(cfg, now=NOW)
        item = next(x for x in listed["items"] if x["submission_id"] == "sub_miss")
        assert item["can_send"] is False

        # send_appeal must refuse BEFORE calling sender/browser, with reason='file_missing' and missing_files
        sender_called = False

        def forbid_sender(*_a, **_k):
            nonlocal sender_called
            sender_called = True
            return {"ok": True, "clicked": True, "confirmed": True}

        res = appeal.send_appeal(conn, cfg, "sub_miss", now=NOW, sender=forbid_sender)
        assert res["ok"] is False
        assert sender_called is False, "AP36 violated: sender/browser was opened despite missing files!"
        assert res.get("reason") == "file_missing", f"Expected reason='file_missing', got {res}"
        missing = set(res.get("missing_files") or [])
        assert missing == {"overview.png", "reach.png"}, f"Expected missing basenames, got {res}"

        # App bridge send also refuses before browser
        app_res = appbridge.verb_appeal_send(cfg, appeal_id="sub_miss", now=NOW, sender=forbid_sender)
        assert app_res["ok"] is False
        assert sender_called is False
    finally:
        conn.close()


@pytest.mark.parametrize("bad_files_json", ["{not json", '"just a string"', '[{"kind":"studio_pdf"}]'])
def test_ap36_unreadable_attachment_list_stops_send_before_browser(
    tmp_path: Path, bad_files_json: str
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        _seed_appeal_with_files(conn, cfg, sub_id="sub_badjson", raw_files_json=bad_files_json)

        sender_called = False

        def forbid_sender(*_a, **_k):
            nonlocal sender_called
            sender_called = True
            return {"ok": True, "clicked": True, "confirmed": True}

        res = appeal.send_appeal(conn, cfg, "sub_badjson", now=NOW, sender=forbid_sender)
        assert res["ok"] is False, f"AP36 violated: unreadable files_json={bad_files_json!r} succeeded: {res}"
        assert sender_called is False
    finally:
        conn.close()


def test_ap36_vanishing_attachment_before_upload_stops_send_in_real_browser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        paths = _seed_appeal_with_files(
            conn,
            cfg,
            sub_id="sub_vanish",
            cr_sub_id="36369999-1111-2222-3333-444455556666",
            file_names=["studio_proof.pdf", "overview.png"],
        )
        vanish_target = paths[1]

        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id="36369999", campaign_title="Foltyn Clipping")]

            # Delete overview.png the moment Chromium fetches the Support page (after send_appeal pre-checks,
            # right before file upload in the browser!)
            orig_serve = site._serve_cr_get

            def serve_and_vanish(h, path):
                if vanish_target.exists():
                    vanish_target.unlink()
                return orig_serve(h, path)

            monkeypatch.setattr(site, "_serve_cr_get", serve_and_vanish)

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_vanish", now=NOW)
                assert res["ok"] is False, f"AP36 violated: vanishing attachment still submitted: {res}"
                assert len(site.submissions) == 0, "AP36 violated: submitted with fewer attachments than prepared for!"
                row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_vanish'").fetchone())
                assert row["sent_at"] is None
                assert row["send_attempted_at"] is None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AP37: draft_revision tracking, stale revision refusal, legacy omit,
#       read-only after attempt, normalized attempted_draft & sent_draft
# ---------------------------------------------------------------------------
def test_ap37_draft_revision_tracks_edits_refuses_stale_revision_and_allows_legacy_omit(
    tmp_path: Path,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        _seed_appeal_with_files(conn, cfg, sub_id="sub_rev", draft_revision=0)

        # 1. Existing row starts with integer draft_revision == 0 in list & show
        listed = appbridge.verb_appeals_list(cfg, now=NOW)
        assert listed["ok"] is True
        item0 = next(x for x in listed["items"] if x["submission_id"] == "sub_rev")
        assert isinstance(item0["draft_revision"], int)
        assert item0["draft_revision"] == 0
        assert item0["sent_draft"] is None

        shown0 = appbridge.verb_appeal_show(cfg, appeal_id="sub_rev", now=NOW)
        assert shown0["ok"] is True
        assert isinstance(shown0["appeal"]["draft_revision"], int)
        assert shown0["appeal"]["draft_revision"] == 0
        assert shown0["appeal"]["sent_draft"] is None

        # 2. Editing draft via appeal-draft-set advances draft_revision (with odd text: emoji + quotes + CRLF)
        edited_text = 'Organic Shorts feed 94.2% 🔥 "Real views"\r\nLine 2 proof attached.'
        set1 = appbridge.dispatch(cfg, ["appeal-draft-set", "--id", "sub_rev", "--text", edited_text])
        assert set1["ok"] is True, f"appeal-draft-set failed: {set1}"
        rev1 = set1["appeal"]["draft_revision"]
        assert isinstance(rev1, int) and rev1 > 0

        # 3. Sending with stale draft_revision=0 refuses with exact code/reason/error and latest appeal
        sender_called = False

        def tracking_sender(row, draft, files, before_click):
            nonlocal sender_called
            sender_called = True
            before_click({"case_id": "36370001", "attempted_draft": draft})
            return {"ok": True, "clicked": True, "confirmed": True, "case_id": "36370001"}

        stale = appbridge.verb_appeal_send(cfg, appeal_id="sub_rev", draft_revision=0, now=NOW, sender=tracking_sender)
        assert stale["ok"] is False
        assert sender_called is False, "Stale revision must refuse before opening browser!"
        assert stale.get("code") == "draft_changed", f"Expected code='draft_changed': {stale}"
        assert stale.get("reason") == "draft_changed", f"Expected reason='draft_changed': {stale}"
        assert stale.get("error") == "This appeal draft changed. Review the latest draft before sending."
        assert stale.get("appeal", {}).get("draft_revision") == rev1

        # CLI-style dispatch with --draft-revision flag also refuses stale revision
        stale_cli = appbridge.dispatch(cfg, ["appeal-send", "--id", "sub_rev", "--draft-revision", "0"])
        assert stale_cli["ok"] is False
        assert stale_cli.get("code") == "draft_changed"
        assert stale_cli.get("reason") == "draft_changed"
        assert stale_cli.get("error") == "This appeal draft changed. Review the latest draft before sending."

        # 4. Sending with matching rev1 succeeds, normalizes CRLF -> LF in attempted_draft, exposes sent_draft
        ok_res = appbridge.verb_appeal_send(cfg, appeal_id="sub_rev", draft_revision=rev1, now=NOW, sender=tracking_sender)
        assert ok_res["ok"] is True, f"Send with current draft_revision={rev1} failed: {ok_res}"
        assert sender_called is True

        expected_norm = edited_text.replace("\r\n", "\n")
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_rev'").fetchone())
        assert row["attempted_draft"] == expected_norm, f"Expected normalized LF attempted_draft, got {row['attempted_draft']!r}"
        assert row["sent_at"] is not None

        shown_sent = appbridge.verb_appeal_show(cfg, appeal_id="sub_rev", now=NOW)
        assert shown_sent["appeal"]["sent_draft"] == expected_norm

        # 5. After an attempt, draft remains read-only
        edit_after = appbridge.dispatch(cfg, ["appeal-draft-set", "--id", "sub_rev", "--text", "Late edit"])
        assert edit_after["ok"] is False, f"AP37 violated: draft was editable after send attempt: {edit_after}"
    finally:
        conn.close()


def test_ap37_legacy_omit_draft_revision_and_hand_recorded_sent_draft_null(tmp_path: Path) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        _seed_appeal_with_files(conn, cfg, sub_id="sub_legacy", draft="Legacy caller draft text.", draft_revision=2)
        _seed_appeal_with_files(conn, cfg, sub_id="sub_hand", draft="Hand sent draft text.", draft_revision=1)

        # Legacy caller omits draft_revision -> binds to current draft it just read and sends
        sent_drafts: list[str] = []

        def ok_sender(row, draft, files, before_click):
            sent_drafts.append(draft)
            before_click({"case_id": "36370001", "attempted_draft": draft})
            return {"ok": True, "clicked": True, "confirmed": True, "case_id": "36370001"}

        res = appbridge.verb_appeal_send(cfg, appeal_id="sub_legacy", draft_revision=None, now=NOW, sender=ok_sender)
        assert res["ok"] is True, f"Legacy caller omitting draft_revision should succeed: {res}"
        assert sent_drafts == ["Legacy caller draft text."]
        shown_leg = appbridge.verb_appeal_show(cfg, appeal_id="sub_legacy", now=NOW)
        assert shown_leg["appeal"]["sent_draft"] == "Legacy caller draft text."

        # Hand-recorded send with no text snapshot returns sent_draft=None
        rec = appeal.record_sent_appeal(
            conn,
            cfg,
            "sub_hand",
            sent_at=(NOW - timedelta(hours=1)).isoformat(),
            case_id="hand1234",
            now=NOW,
        )
        assert rec["ok"] is True
        shown_hand = appbridge.verb_appeal_show(cfg, appeal_id="sub_hand", now=NOW)
        assert shown_hand["appeal"]["state"] == "sent"
        assert shown_hand["appeal"]["sent_at"] is not None
        assert shown_hand["appeal"]["sent_draft"] is None, (
            f"AP37 requires hand-recorded send without snapshot to return sent_draft=None, got {shown_hand['appeal']['sent_draft']!r}"
        )
    finally:
        conn.close()


def test_ap37_regenerating_evidence_pack_advances_draft_revision(tmp_path: Path) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        _seed_appeal_with_files(conn, cfg, sub_id="sub_regen", draft_revision=1, state="pending_evidence")

        before = appbridge.verb_appeal_show(cfg, appeal_id="sub_regen", now=NOW)
        rev_before = before["appeal"]["draft_revision"]

        appeal.gather_evidence(
            conn,
            cfg,
            "sub_regen",
            now=NOW,
            metrics_reader=lambda *_a, **_k: {"views": 29400, "likes": 190, "comments": 14},
            studio_reader=lambda *_a, **_k: {
                "views": 29400,
                "engaged_views": 14700,
                "stayed_to_watch_pct": 74.3,
                "avg_view_duration_s": 22,
                "organic_share_pct": 94.2,
                "external_plus_direct_pct": 1.2,
                "traffic_sources": {"shorts_feed": 94.2, "external": 0.8},
            },
            all_clips_studio_reader=lambda *_a, **_k: [],
            recorder=lambda *_a, **_k: None,
        )

        after = appbridge.verb_appeal_show(cfg, appeal_id="sub_regen", now=NOW)
        rev_after = after["appeal"]["draft_revision"]
        assert isinstance(rev_after, int) and rev_after > rev_before, (
            f"AP37 requires regenerating evidence pack to advance draft_revision: before={rev_before}, after={rev_after}"
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Fixed-seed generated-input state test (AP37)
# ---------------------------------------------------------------------------
def test_ap37_seeded_draft_revision_lifecycle(tmp_path: Path) -> None:
    rng = random.Random(3720261228)
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        _seed_appeal_with_files(conn, cfg, sub_id="sub_s37", draft="Initial draft.", draft_revision=0)

        current_rev = 0
        current_text = "Initial draft."
        for step in range(8):
            new_text = f"Revision {step + 1}: organic proof #{rng.randint(100, 999)}!\r\nSecond line."
            r = appbridge.verb_appeal_draft_set(cfg, appeal_id="sub_s37", text=new_text, now=NOW + timedelta(minutes=step))
            assert r["ok"] is True
            next_rev = r["appeal"]["draft_revision"]
            assert isinstance(next_rev, int) and next_rev > current_rev

            # Any earlier revision must be refused with draft_changed
            stale_rev = rng.randint(0, current_rev)
            bad = appbridge.verb_appeal_send(
                cfg,
                appeal_id="sub_s37",
                draft_revision=stale_rev,
                now=NOW + timedelta(minutes=step),
                sender=lambda *_a, **_k: {"ok": True, "clicked": True, "confirmed": True},
            )
            assert bad["ok"] is False
            assert bad.get("code") == "draft_changed"
            assert bad.get("reason") == "draft_changed"
            assert bad["appeal"]["draft_revision"] == next_rev

            current_rev = next_rev
            current_text = new_text

        # Final send with exact latest revision succeeds and stores normalized LF text
        res = appbridge.verb_appeal_send(
            cfg,
            appeal_id="sub_s37",
            draft_revision=current_rev,
            now=NOW + timedelta(minutes=20),
            sender=lambda row, draft, files, before_click: (
                before_click({"case_id": "36370001", "attempted_draft": draft}),
                {"ok": True, "clicked": True, "confirmed": True, "case_id": "36370001"},
            )[1],
        )
        assert res["ok"] is True
        shown = appbridge.verb_appeal_show(cfg, appeal_id="sub_s37", now=NOW + timedelta(minutes=20))
        assert shown["appeal"]["sent_draft"] == current_text.replace("\r\n", "\n")

        # Further draft edits must be refused
        late = appbridge.verb_appeal_draft_set(cfg, appeal_id="sub_s37", text="Cannot edit now", now=NOW + timedelta(minutes=25))
        assert late["ok"] is False
    finally:
        conn.close()
