"""Real-Chromium browser tests for AP23(e) wider upload verification rules.

Covers:
- One refused file among several with different page wordings ("too large",
  "could not be added", "skipped", and silent omission from the field),
  at every position (first, middle, last).
- A page that clears the upload input after accepting files, both when all
  files are accepted (must still send) and when one file was turned down
  with a refusal line (must stop without sending).
- Files whose own names contain words like "failed" or "rejected" and were
  accepted cleanly by the page (must still send).
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from autoclip import appeal, db
from autoclip.config import Account, Config
from autoclip.types import Campaign
from appeal_site_kit import (
    LocalAppealSite,
    SupportCase,
    patch_appeal_browser,
)


@pytest.fixture(autouse=True)
def guards():
    """Override conftest guard: real headless Chromium needs subprocess and loopback sockets."""
    yield


NOW = datetime(2026, 12, 27, 15, 0, tzinfo=timezone.utc)


def _cfg(tmp_path: Path, *, mode: str = "auto") -> Config:
    home = tmp_path / "home"
    (home / "profiles" / "marketplace_contentrewards").mkdir(parents=True, exist_ok=True)
    cfg = Config(
        home=home,
        data_dir=tmp_path / "data",
        accounts=[
            Account(
                id="yt_up",
                platform="youtube",
                handle="@ytup",
                profile_dir=home / "profiles" / "yt_up",
                niche="gaming",
                active=True,
            )
        ],
        settings={"appeals": {"mode": mode, "max_per_day": 1, "about": ""}},
    )
    cfg.ensure_dirs()
    cr_prof = home / "profiles" / "contentrewards"
    cr_prof.mkdir(parents=True, exist_ok=True)
    cfg.settings["marketplace_profile_dir"] = str(cr_prof)
    return cfg


def _seed_appeal_with_files(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    sub_id: str = "sub_u1",
    case_id: str = "a1b2c3d4",
    filenames: list[str],
) -> list[dict]:
    camp_id = "camp_u1"
    camp_title = "Foltyn Clipping"
    camp = Campaign(
        id=camp_id,
        source="contentrewards",
        url=f"https://contentrewards.com/c/{camp_id}",
        title=camp_title,
        brief_text="Post gameplay highlights.",
        score_factors={"inputs": {"org_verified": False}},
        status="joined",
        platforms=["youtube"],
    )
    db.upsert_campaign(conn, camp)
    clip_id = f"clip_{sub_id}"
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        (clip_id, camp_id, f"{clip_id}.mp4", json.dumps({"caption": "Highlight #ad", "title": "Highlight"}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            clip_id,
            "yt_up",
            "youtube",
            f"idem-{sub_id}",
            f"https://www.youtube.com/shorts/Up{sub_id[-6:]:0<9}",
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
            f"{case_id}-9999-0000-1111-222233334444",
            post_id,
            camp_id,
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
    folder.mkdir(parents=True, exist_ok=True)
    file_entries: list[dict] = []
    for i, name in enumerate(filenames):
        p = folder / name
        if name.endswith(".pdf"):
            p.write_bytes(b"%PDF-1.4\n1 0 obj <<>> endobj\ntrailer <<>>\n%%EOF\n")
            kind = "studio_pdf"
        else:
            p.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes([i + 1]) * 48)
            kind = "screenshot"
        file_entries.append({"kind": kind, "path": str(p), "bytes": p.stat().st_size})

    (folder / "evidence.json").write_text(
        json.dumps(
            {
                "evidence": {
                    "submission": {
                        "category": "engagement",
                        "rejection_note": "Low engagement / suspected botted views",
                        "platform": "youtube",
                        "campaign_title": camp_title,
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

    conn.execute(
        "INSERT INTO appeals("
        "submission_id, cr_submission_id, post_id, campaign_id, account_id, platform, clip_title, "
        "rejection_note, category, rejected_at, deadline_at, org_verified, case_id, state, verdict, "
        "draft, evidence_dir, files_json, organic_proven, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            f"{case_id}-9999-0000-1111-222233334444",
            post_id,
            camp_id,
            "yt_up",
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
            "Views are 29,400 with 94.2% Shorts feed traffic in YouTube Studio. Evidence attached.",
            str(folder),
            json.dumps(file_entries),
            1,
            NOW.isoformat(),
            NOW.isoformat(),
        ),
    )
    conn.commit()
    return file_entries


@pytest.mark.parametrize(
    "wording",
    ["too_large", "could_not_be_added", "skipped", "silent_missing"],
)
@pytest.mark.parametrize("drop_pos", [0, 1, 2], ids=["first", "middle", "last"])
def test_ap23e_refused_file_wordings_and_positions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wording: str,
    drop_pos: int,
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    names = ["alpha_proof.png", "beta_proof.png", "gamma_proof.png"]
    _seed_appeal_with_files(conn, cfg, filenames=names)

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        site.support_drop_file_names = {names[drop_pos]}
        site.support_drop_wording = wording

        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_u1", now=NOW)

        assert res["ok"] is False, f"Expected stop for wording={wording} pos={drop_pos}, got {res}"
        assert res.get("reason") in ("file_not_uploaded", "file_upload_error")
        assert len(site.submissions) == 0
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_u1'").fetchone())
        assert row["state"] == "needs_review"
        assert row["send_attempted_at"] is None
    conn.close()


@pytest.mark.parametrize("wording", ["too_large", "could_not_be_added", "skipped"])
def test_ap23e_cleared_input_with_refusal_wording_still_stops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wording: str,
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    names = ["alpha_proof.png", "beta_proof.png", "gamma_proof.png"]
    _seed_appeal_with_files(conn, cfg, filenames=names)

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        site.support_clear_input_after_accept = True
        site.support_drop_file_names = {"beta_proof.png"}
        site.support_drop_wording = wording

        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_u1", now=NOW)

        assert res["ok"] is False, f"Cleared input with refusal wording={wording} must stop: {res}"
        assert res.get("reason") in ("file_not_uploaded", "file_upload_error")
        assert len(site.submissions) == 0
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_u1'").fetchone())
        assert row["state"] == "needs_review"
        assert row["send_attempted_at"] is None
    conn.close()


def test_ap23e_page_that_clears_upload_field_after_taking_all_files_still_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    names = ["alpha_proof.png", "beta_proof.png", "studio_report.pdf"]
    _seed_appeal_with_files(conn, cfg, filenames=names)

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        site.support_clear_input_after_accept = True

        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_u1", now=NOW)

        assert res["ok"] is True, f"Field-clearing page that took all files must send: {res}"
        assert len(site.submissions) == 1
        sent_names = sorted(f["name"] for f in site.submissions[0]["files"])
        assert sent_names == sorted(names)
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_u1'").fetchone())
        assert row["state"] == "sent"
        assert row["sent_at"] is not None
    conn.close()


@pytest.mark.parametrize("clear_input", [False, True], ids=["kept_in_input", "cleared_input"])
def test_ap23e_filename_containing_failed_or_rejected_still_sends(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clear_input: bool,
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    names = ["rejected_clip_proof.png", "failed_check_shot.png", "studio_all_clips.pdf"]
    _seed_appeal_with_files(conn, cfg, filenames=names)

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        site.support_clear_input_after_accept = clear_input

        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_u1", now=NOW)

        assert res["ok"] is True, f"Accepted filenames with failed/rejected words must send: {res}"
        assert len(site.submissions) == 1
        sent_names = sorted(f["name"] for f in site.submissions[0]["files"])
        assert sent_names == sorted(names)
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_u1'").fetchone())
        assert row["state"] == "sent"
    conn.close()
