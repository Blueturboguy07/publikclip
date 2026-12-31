"""Independent blind rule tests for AP33: identify one open rejection before filling the form."""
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


NOW = datetime(2026, 12, 28, 3, 45, 0, tzinfo=timezone.utc)


def _setup_home(tmp_path: Path) -> Config:
    home = tmp_path / "home"
    data_dir = tmp_path / "data"
    cr_prof = home / "profiles" / "marketplace_contentrewards"
    yt_prof = home / "profiles" / "yt_ap33"
    for d in (home, data_dir, cr_prof, yt_prof):
        d.mkdir(parents=True, exist_ok=True)
    yaml_data = {
        "accounts": [
            {
                "id": "yt_ap33",
                "platform": "youtube",
                "handle": "@ytap33",
                "channel_id": "UCap331234567890abcd",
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
        ("sub_prior_33", "camp_prior", "yt_ap33", "youtube", "engagement", "sent", "strong", 1, ts, ts, ts, ts),
    )
    conn.commit()


def _seed_appeal(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    sub_id: str,
    cr_sub_id: str | None,
    case_id: str | None = None,
    campaign_title: str = "Foltyn Clipping",
    draft: str = "Organic Shorts views at 94.2%. Proof PDF attached.",
) -> None:
    camp_id = f"camp_{sub_id}"
    camp = Campaign(
        id=camp_id,
        source="contentrewards",
        url=f"https://contentrewards.com/c/{camp_id}",
        title=campaign_title,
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
        (clip_id, camp_id, f"{clip_id}.mp4", json.dumps({"caption": "Clutch #ad", "title": "Clutch"}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (clip_id, "yt_ap33", "youtube", f"idem-{sub_id}", f"https://www.youtube.com/shorts/C33{sub_id[-7:]:0<7}", "published", (NOW - timedelta(days=5)).isoformat()),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (sub_id, cr_sub_id, post_id, camp_id, "submitted", "rejected", "Suspected botted views", (NOW - timedelta(days=2)).isoformat()),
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
        "rejection_note, category, rejected_at, deadline_at, org_verified, case_id, state, verdict, "
        "reasons_json, draft, draft_revision, evidence_dir, files_json, organic_proven, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            cr_sub_id,
            post_id,
            camp_id,
            "yt_ap33",
            "youtube",
            "Clutch Highlight",
            "Suspected botted views",
            "engagement",
            (NOW - timedelta(days=2)).isoformat(),
            (NOW + timedelta(days=28)).isoformat(),
            0,
            case_id,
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


# ---------------------------------------------------------------------------
# 1. Full cr_submission_id OR 8-char display ID matches; stored case_id used
#    only when cr_submission_id is absent
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "cr_sub_id,cached_case_id,panel_case_id",
    [
        ("11223344-aaaa-bbbb-cccc-ddddeeeeffff", None, "11223344-aaaa-bbbb-cccc-ddddeeeeffff"),
        ("11223344-aaaa-bbbb-cccc-ddddeeeeffff", None, "11223344"),
        (None, "99887766", "99887766"),
    ],
)
def test_ap33_matches_full_id_8char_id_or_fallback_case_id_when_cr_id_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cr_sub_id: str | None,
    cached_case_id: str | None,
    panel_case_id: str,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        _seed_appeal(conn, cfg, sub_id="sub_match", cr_sub_id=cr_sub_id, case_id=cached_case_id)

        with LocalAppealSite() as site:
            # Include a distractor Inbox case from the SAME campaign with a different Case ID
            site.support_cases = [
                SupportCase(case_id="00001111", campaign_title="Foltyn Clipping"),
                SupportCase(case_id=panel_case_id, campaign_title="Foltyn Clipping"),
            ]
            site.support_post_submit_mode = "with_date"

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_match", now=NOW)
                assert res["ok"] is True, f"Expected match for panel_case_id={panel_case_id!r}: {res}"
                assert len(site.submissions) == 1
                assert site.submissions[0]["case_id"] == panel_case_id
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. Conflicting cached case_id never overrides cr_submission_id, and
#    requesting via that conflicting alias is refused
# ---------------------------------------------------------------------------
def test_ap33_conflicting_cached_case_id_never_overrides_and_alias_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        # cr_submission_id starts with aaaa1111, but cached case_id says bbbb2222 (conflict!)
        _seed_appeal(
            conn,
            cfg,
            sub_id="sub_conflict",
            cr_sub_id="aaaa1111-0000-0000-0000-000000000000",
            case_id="bbbb2222",
        )

        # A request using the conflicting alias bbbb2222 must be refused before browser
        alias_sender_called = False

        def forbid_alias_sender(*_a, **_k):
            nonlocal alias_sender_called
            alias_sender_called = True
            return {"ok": True, "clicked": True, "confirmed": True}

        alias_res = appeal.send_appeal(conn, cfg, "bbbb2222", now=NOW, sender=forbid_alias_sender)
        assert alias_res["ok"] is False, f"AP33 violated: conflicting case_id alias was accepted: {alias_res}"
        assert alias_sender_called is False, "AP33 violated: sender was invoked for conflicting case_id alias!"
        assert alias_res.get("reason") == "case_unverified", f"Expected case_unverified, got {alias_res}"
        app_alias = appbridge.verb_appeal_send(cfg, appeal_id="bbbb2222", now=NOW, sender=forbid_alias_sender)
        assert app_alias["ok"] is False, f"AP33 violated: app bridge accepted conflicting alias: {app_alias}"
        assert alias_sender_called is False

        # Even if Inbox ONLY has bbbb2222 (the conflicting cached case_id), sending by sub_conflict
        # must NOT match bbbb2222 because cr_submission_id (aaaa1111...) takes precedence!
        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id="bbbb2222", campaign_title="Foltyn Clipping")]
            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_conflict", now=NOW)
                assert res["ok"] is False, f"AP33 violated: conflicting cached case_id overrode cr_submission_id: {res}"
                assert res.get("reason") == "case_unverified", f"Expected case_unverified, got {res}"
                assert len(site.submissions) == 0

                row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_conflict'").fetchone())
                assert row["state"] == "needs_review"
                assert row["send_attempted_at"] is None
                assert row["sent_at"] is None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. Alternate appeal ID resolving to multiple DB rows is refused
# ---------------------------------------------------------------------------
def test_ap33_ambiguous_alternate_id_resolving_to_multiple_rows_is_refused(tmp_path: Path) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        # Two rows share the same cached case_id "dup55555" (no cr_submission_id)
        _seed_appeal(conn, cfg, sub_id="sub_dup_a", cr_sub_id=None, case_id="dup55555")
        _seed_appeal(conn, cfg, sub_id="sub_dup_b", cr_sub_id=None, case_id="dup55555")

        called = False

        def forbid_sender(*_a, **_k):
            nonlocal called
            called = True
            return {"ok": True, "clicked": True, "confirmed": True}

        res = appeal.send_appeal(conn, cfg, "dup55555", now=NOW, sender=forbid_sender)
        assert res["ok"] is False, f"AP33 violated: ambiguous alternate ID was accepted: {res}"
        assert called is False

        app_res = appbridge.dispatch(cfg, ["appeal-send", "--id", "dup55555"])
        assert app_res["ok"] is False
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. Campaign title + sidebar text alone never identify a case;
#    no match, multiple matches, or unreadable Case ID -> needs_review,
#    reason='case_unverified', zero click intent
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "scenario,cases",
    [
        (
            "title_and_sidebar_only_wrong_detail_id",
            [SupportCase(case_id="abcd1234", display_case_id="99990000", campaign_title="Foltyn Clipping")],
        ),
        (
            "no_matching_inbox_case",
            [SupportCase(case_id="77776666", campaign_title="Foltyn Clipping")],
        ),
        (
            "multiple_matching_inbox_cases",
            [
                SupportCase(case_id="abcd1234", campaign_title="Foltyn Clipping"),
                SupportCase(case_id="abcd1234", campaign_title="Foltyn Clipping", clip_title="Other Clip"),
            ],
        ),
        (
            "unreadable_blank_case_id_among_matching_campaign",
            [
                SupportCase(case_id="abcd1234", campaign_title="Foltyn Clipping"),
                SupportCase(case_id="xxxx0000", display_case_id="", campaign_title="Foltyn Clipping"),
            ],
        ),
    ],
)
def test_ap33_unverified_inbox_cases_stop_in_needs_review_with_case_unverified_and_no_intent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    cases: list[SupportCase],
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        _seed_appeal(
            conn,
            cfg,
            sub_id="sub_unv",
            cr_sub_id="abcd1234-1111-2222-3333-444455556666",
            campaign_title="Foltyn Clipping",
        )

        with LocalAppealSite() as site:
            site.support_cases = cases
            site.support_show_sidebar_case_ids = True

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_unv", now=NOW)
                assert res["ok"] is False, f"AP33 violated for {scenario}: {res}"
                assert res.get("reason") == "case_unverified", (
                    f"AP33 requires reason='case_unverified' for {scenario}, got {res}"
                )
                assert len(site.submissions) == 0

                row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_unv'").fetchone())
                assert row["state"] == "needs_review", f"Expected needs_review for {scenario}, got {row['state']!r}"
                assert row["send_attempted_at"] is None
                assert row["sent_at"] is None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. Unique case must show exactly one "Appealed: Not yet" before filling and
#    before click intent; case/textarea tamper before final press stops send;
#    positive existing appeal follows AP23(a)
# ---------------------------------------------------------------------------
def test_ap33_duplicate_appealed_not_yet_line_refuses_without_clicking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        _seed_appeal(conn, cfg, sub_id="sub_dup_ny", cr_sub_id="55443322-1111-2222-3333-444455556666")

        with LocalAppealSite() as site:
            site.support_cases = [
                SupportCase(
                    case_id="55443322",
                    campaign_title="Foltyn Clipping",
                    appealed="Not yet",
                    extra_appealed_line="Not yet",
                )
            ]
            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_dup_ny", now=NOW)
                assert res["ok"] is False, f"AP33 violated: case with two 'Appealed: Not yet' lines was clicked: {res}"
                assert len(site.submissions) == 0
                row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_dup_ny'").fetchone())
                assert row["send_attempted_at"] is None
                assert row["sent_at"] is None
    finally:
        conn.close()


@pytest.mark.parametrize("tamper_mode", ["change_case_id", "change_appealed", "tamper_textarea"])
def test_ap33_pre_click_panel_or_textarea_tamper_stops_before_clicking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper_mode: str
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        _seed_appeal(conn, cfg, sub_id="sub_tamper", cr_sub_id="66554433-1111-2222-3333-444455556666")

        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id="66554433", campaign_title="Foltyn Clipping")]
            site.support_mutate_before_click = tamper_mode

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_tamper", now=NOW)
                assert res["ok"] is False, f"AP33 violated: tamper_mode={tamper_mode} still clicked: {res}"
                assert len(site.submissions) == 0
                row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_tamper'").fetchone())
                assert row["send_attempted_at"] is None
                assert row["sent_at"] is None
    finally:
        conn.close()


def test_ap33_positive_existing_appeal_on_unique_case_handled_as_ap23(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        _seed_appeal(conn, cfg, sub_id="sub_already33", cr_sub_id="77665544-1111-2222-3333-444455556666")

        with LocalAppealSite() as site:
            site.support_cases = [
                SupportCase(
                    case_id="77665544",
                    campaign_title="Foltyn Clipping",
                    appealed="2026-12-26",
                    show_appeal_form=True,
                )
            ]
            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_already33", now=NOW)
                assert res["ok"] is False
                assert res.get("reason") == "already_appealed"
                assert len(site.submissions) == 0
                row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_already33'").fetchone())
                assert row["state"] == "sent"
                assert row["sent_at"] is None
                assert row["send_attempted_at"] is None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 6. AP33: Before committing click intent, sender rechecks cr_submission_id in SQLite
# ---------------------------------------------------------------------------
def test_ap33_sqlite_submission_id_changed_before_click_intent_refuses(tmp_path: Path) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        _seed_appeal(conn, cfg, sub_id="sub_dbchg", cr_sub_id="88776655-1111-2222-3333-444455556666")

        clicked = False

        def sender_mutating_sqlite(row, draft, files, before_click):
            nonlocal clicked
            # Simulate another writer changing cr_submission_id in SQLite before click intent
            conn2 = db.connect(cfg)
            try:
                conn2.execute(
                    "UPDATE submissions SET cr_submission_id=? WHERE id=?",
                    ("99990000-1111-2222-3333-444455556666", "sub_dbchg"),
                )
                conn2.execute(
                    "UPDATE appeals SET cr_submission_id=? WHERE submission_id=?",
                    ("99990000-1111-2222-3333-444455556666", "sub_dbchg"),
                )
                conn2.commit()
            finally:
                conn2.close()
            before_click({"case_id": "88776655", "attempted_draft": draft})
            clicked = True
            return {"ok": True, "clicked": True, "confirmed": True, "case_id": "88776655"}

        res = appeal.send_appeal(conn, cfg, "sub_dbchg", now=NOW, sender=sender_mutating_sqlite)
        assert res["ok"] is False, f"AP33 violated: click intent succeeded after SQLite cr_submission_id changed: {res}"
        assert clicked is False, "Click must not occur after SQLite submission ID mismatch!"
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_dbchg'").fetchone())
        assert row["send_attempted_at"] is None
        assert row["sent_at"] is None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 7. Fixed-seed generated-input test (AP33)
# ---------------------------------------------------------------------------
def test_ap33_seeded_case_matching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(3320261228)
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_sent(conn)
        with LocalAppealSite() as site:
            with patch_appeal_browser(monkeypatch, site):
                for i in range(6):
                    sub_id = f"sub_s33_{i}"
                    cid8 = f"33{i:06x}"
                    full_id = f"{cid8}-aaaa-bbbb-cccc-ddddeeeeffff"
                    _seed_appeal(conn, cfg, sub_id=sub_id, cr_sub_id=full_id, campaign_title="Foltyn Clipping")

                    kind = rng.choice(["unique_8", "unique_full", "none", "dup", "unreadable"])
                    distractor = SupportCase(case_id=f"99{i:06x}", campaign_title="Foltyn Clipping")
                    if kind == "unique_8":
                        cases = [distractor, SupportCase(case_id=cid8, campaign_title="Foltyn Clipping")]
                        expect_ok = True
                    elif kind == "unique_full":
                        cases = [distractor, SupportCase(case_id=full_id, campaign_title="Foltyn Clipping")]
                        expect_ok = True
                    elif kind == "none":
                        cases = [distractor]
                        expect_ok = False
                    elif kind == "dup":
                        cases = [
                            SupportCase(case_id=cid8, campaign_title="Foltyn Clipping"),
                            SupportCase(case_id=cid8, campaign_title="Foltyn Clipping", clip_title="Second"),
                        ]
                        expect_ok = False
                    else:
                        cases = [
                            SupportCase(case_id=cid8, campaign_title="Foltyn Clipping"),
                            SupportCase(case_id=f"ee{i:06x}", display_case_id="", campaign_title="Foltyn Clipping"),
                        ]
                        expect_ok = False

                    rng.shuffle(cases)
                    site.support_cases = cases
                    site.support_post_submit_mode = "with_date"
                    before = len(site.submissions)

                    res = appeal.send_appeal(conn, cfg, sub_id, now=NOW + timedelta(days=i + 1))
                    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
                    if expect_ok:
                        assert res["ok"] is True, f"Seeded {kind} should succeed: {res}"
                        assert len(site.submissions) == before + 1
                        assert row["state"] == "sent"
                    else:
                        assert res["ok"] is False, f"Seeded {kind} should fail: {res}"
                        assert res.get("reason") == "case_unverified"
                        assert len(site.submissions) == before
                        assert row["state"] == "needs_review"
                        assert row["send_attempted_at"] is None
    finally:
        conn.close()
