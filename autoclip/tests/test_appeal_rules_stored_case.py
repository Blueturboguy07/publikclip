"""Independent blind rule tests for stored case_id after pressing an appeal.

Derived strictly from AP15, AP23, AP25, AP33, and AP34 in autoclip/docs/INVARIANTS.md.
Verifies through the real sender against LocalAppealSite (real headless Chromium) that:
- After an appeal is pressed, the case number stored in SQLite `appeals.case_id`
  and shown by `autoclip appeal list --json` / `show` / app listing is the exact
  case the send was aimed at.
- Variants covered:
  1. Page shows the same case after press (8-char display ID and full UUID).
  2. Page shows another case after press.
  3. Page shows several cases (multi-case Inbox with sidebar IDs, switch to another
     case, and detail panel showing multiple Case IDs after press in both DOM orders).
  4. Page shows no case at all (after press: unreadable_case, general_msg, lost_form,
     sign_in; and before press: empty Inbox).
  5. Clip had a known case before the send (stored case_id alone, or with cr_submission_id).
  6. Clip had no stored case before the send and the page offered exactly one case
     (with cr_submission_id matching it; and with neither cr_submission_id nor case_id,
     which AP33 must refuse without pressing).
  7. Process restart after press (hard SIGKILL immediately after press, and clean
     restart after confirmed and unconfirmed presses).
  8. A later real outcome reading (`follow_outcomes` against LocalAppealSite) for
     another case (both Approved and Rejected in Done) never changes this clip's appeal.
  9. A fixed-seed generated-input property test across these page variants sized to
     complete in about a minute.
"""
from __future__ import annotations

import io
import json
import os
import random
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import pytest
import yaml

from appeal_site_kit import LocalAppealSite, SupportCase, patch_appeal_browser
from autoclip import appeal, appbridge, cli, db
from autoclip.config import Config, load as load_cfg
from autoclip.types import Campaign


@pytest.fixture(autouse=True)
def guards():
    """Real headless Chromium needs subprocess and loopback sockets."""
    yield


NOW = datetime(2026, 12, 28, 6, 0, 0, tzinfo=timezone.utc)
AUTOCLIP_ROOT = Path(__file__).resolve().parent.parent


class _ExtendedAppealSite(LocalAppealSite):
    """LocalAppealSite extended with post-press multi-case detail-panel variants."""

    def _send(
        self,
        h: BaseHTTPRequestHandler,
        status: int,
        body: bytes | str,
        ctype: str = "text/html; charset=utf-8",
    ) -> None:
        if (
            self.support_post_submit_mode in ("multiple_detail_cases_prepend", "multiple_detail_cases_append")
            and isinstance(body, str)
            and "else if (mode === 'other_case')" in body
        ):
            extra_branches = (
                "else if (mode === 'multiple_detail_cases_prepend') {\n"
                "        const oc = CFG.other_case_id || 'ffff9999';\n"
                "        const grid = document.querySelector('.details-grid');\n"
                "        if (grid) {\n"
                "          const lbl = document.createElement('div');\n"
                "          lbl.textContent = 'Case ID';\n"
                "          const val = document.createElement('div');\n"
                "          val.textContent = oc;\n"
                "          grid.insertBefore(val, grid.firstChild);\n"
                "          grid.insertBefore(lbl, grid.firstChild);\n"
                "        }\n"
                "        if (appEl) appEl.textContent = '2026-12-28';\n"
                "        if (statusEl) statusEl.textContent = 'Appeal submitted. Waiting for review.';\n"
                "        btn.disabled = true;\n"
                "      } else if (mode === 'multiple_detail_cases_append') {\n"
                "        const oc = CFG.other_case_id || 'ffff9999';\n"
                "        const grid = document.querySelector('.details-grid');\n"
                "        if (grid) {\n"
                "          const lbl = document.createElement('div');\n"
                "          lbl.textContent = 'Case ID';\n"
                "          const val = document.createElement('div');\n"
                "          val.textContent = oc;\n"
                "          grid.appendChild(lbl);\n"
                "          grid.appendChild(val);\n"
                "        }\n"
                "        if (appEl) appEl.textContent = '2026-12-28';\n"
                "        if (statusEl) statusEl.textContent = 'Appeal submitted. Waiting for review.';\n"
                "        btn.disabled = true;\n"
                "      } else if (mode === 'other_case')"
            )
            body = body.replace("else if (mode === 'other_case')", extra_branches, 1)
        super()._send(h, status, body, ctype)


def _setup_home(base_dir: Path, *, mode: str = "auto") -> Config:
    home = base_dir / "home"
    data_dir = base_dir / "data"
    cr_prof = home / "profiles" / "marketplace_contentrewards"
    yt_prof = home / "profiles" / "yt_case"
    for d in (home, data_dir, cr_prof, yt_prof):
        d.mkdir(parents=True, exist_ok=True)
    yaml_data = {
        "accounts": [
            {
                "id": "yt_case",
                "platform": "youtube",
                "handle": "@ytcase",
                "channel_id": "UCcase1234567890abcd",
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
    (home / "accounts.yaml").write_text(
        yaml.safe_dump(yaml_data, sort_keys=False), encoding="utf-8"
    )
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
                    "clip": {
                        "caption": "Clutch highlight #ad",
                        "title": "Clutch highlight",
                        "hashtags": ["#ad"],
                        "paid_label": False,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    return [
        {
            "kind": "studio_pdf",
            "path": str(pdf),
            "size_bytes": pdf.stat().st_size,
            "mime": "application/pdf",
        }
    ]


def _seed_prior_resolved(conn: sqlite3.Connection, *, days_ago: int = 5) -> None:
    """Seed one resolved prior appeal so AP9's first-appeal-ever gate is satisfied
    without adding an open row that follow_outcomes would also poll."""
    ts = (NOW - timedelta(days=days_ago)).isoformat()
    conn.execute(
        "INSERT INTO appeals(submission_id, campaign_id, account_id, platform, category, "
        "case_id, state, verdict, outcome, outcome_at, organic_proven, sent_at, "
        "send_attempted_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            "sub_prior_done",
            "camp_prior",
            "yt_case",
            "youtube",
            "engagement",
            "prior000",
            "won",
            "strong",
            "won",
            ts,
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
    cr_sub_id: str | None,
    case_id: str | None = None,
    campaign_title: str = "Foltyn Clipping",
    draft: str = "Organic Shorts views at 94.2% with 74.3% stayed to watch. Proof attached.",
) -> list[dict[str, Any]]:
    camp = Campaign(
        id="camp_case",
        source="contentrewards",
        url="https://contentrewards.com/c/camp_case",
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
        (
            clip_id,
            "camp_case",
            f"{clip_id}.mp4",
            json.dumps({"caption": "Clutch highlight #ad", "title": "Clutch highlight"}),
            "posted",
        ),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            clip_id,
            "yt_case",
            "youtube",
            f"idem-{sub_id}",
            f"https://www.youtube.com/shorts/Cas{sub_id[-7:]:0<7}",
            "published",
            (NOW - timedelta(days=5)).isoformat(),
        ),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, "
        "rejection_note, cr_reviewed_at) VALUES (?,?,?,?,?,?,?,?)",
        (
            sub_id,
            cr_sub_id,
            post_id,
            "camp_case",
            "submitted",
            "rejected",
            "Suspected botted views",
            (NOW - timedelta(days=2)).isoformat(),
        ),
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
            "camp_case",
            "yt_case",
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


def _cli_appeal_list_json(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    monkeypatch.setenv("AUTOCLIP_HOME", str(cfg.home))
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["appeal", "list", "--json"])
    assert rc == 0, f"autoclip appeal list --json failed with rc={rc}: {buf.getvalue()!r}"
    data = json.loads(buf.getvalue())
    assert isinstance(data, list)
    return data


def _cli_appeal_list_text(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("AUTOCLIP_HOME", str(cfg.home))
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["appeal", "list"])
    assert rc == 0, f"autoclip appeal list failed with rc={rc}"
    return buf.getvalue()


def _cli_appeal_show_json(cfg: Config, sub_id: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("AUTOCLIP_HOME", str(cfg.home))
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["appeal", "show", sub_id, "--json"])
    assert rc == 0, f"autoclip appeal show {sub_id} --json failed with rc={rc}"
    data = json.loads(buf.getvalue())
    assert isinstance(data, dict)
    return data


def _assert_stored_case_and_listing(
    conn: sqlite3.Connection,
    cfg: Config,
    sub_id: str,
    *,
    expected_state: str,
    expected_case_id: str | None,
    expect_sent_at: bool,
    expect_attempted: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
    assert row["state"] == expected_state, (
        f"DB state mismatch for {sub_id}: expected {expected_state!r}, got {row['state']!r}"
    )
    assert row["case_id"] == expected_case_id, (
        f"DB stored case_id mismatch for {sub_id}: expected {expected_case_id!r}, got {row['case_id']!r}"
    )
    if expect_sent_at:
        assert row["sent_at"] is not None, f"Expected sent_at for {sub_id} in state={expected_state}"
    else:
        assert row["sent_at"] is None, f"Expected no sent_at for {sub_id} in state={expected_state}, got {row['sent_at']!r}"
    if expect_attempted:
        assert row["send_attempted_at"] is not None, f"Expected send_attempted_at for {sub_id}"
    else:
        assert row["send_attempted_at"] is None, f"Expected no send_attempted_at for {sub_id}"

    # Verify `autoclip appeal list --json`
    listed_json = _cli_appeal_list_json(cfg, monkeypatch)
    cli_item = next((x for x in listed_json if x.get("submission_id") == sub_id), None)
    assert cli_item is not None, f"{sub_id} missing from `autoclip appeal list --json`"
    assert cli_item["state"] == expected_state, (
        f"`autoclip appeal list --json` state mismatch: expected {expected_state!r}, got {cli_item['state']!r}"
    )
    assert cli_item["case_id"] == expected_case_id, (
        f"`autoclip appeal list --json` case_id mismatch: expected {expected_case_id!r}, got {cli_item['case_id']!r}"
    )

    # Verify plain `autoclip appeal list` mentions submission and state
    listed_text = _cli_appeal_list_text(cfg, monkeypatch)
    assert sub_id in listed_text
    assert f"state={expected_state}" in listed_text

    # Verify `autoclip appeal show <id> --json`
    shown_cli = _cli_appeal_show_json(cfg, sub_id, monkeypatch)
    assert shown_cli["state"] == expected_state
    assert shown_cli["case_id"] == expected_case_id

    # Verify app listing agrees
    app_listed = appbridge.verb_appeals_list(cfg, now=NOW)
    assert app_listed["ok"] is True
    app_item = next((x for x in app_listed["items"] if x.get("submission_id") == sub_id), None)
    assert app_item is not None
    assert app_item["state"] == expected_state
    assert app_item["case_id"] == expected_case_id

    return row


def _assert_other_case_outcome_never_changes_appeal(
    conn: sqlite3.Connection,
    cfg: Config,
    site: LocalAppealSite,
    sub_id: str,
    *,
    other_case_ids: list[str],
    aimed_case_id: str | None,
    expected_state: str,
    expected_case_id: str | None,
    expected_sent_at: str | None,
    monkeypatch: pytest.MonkeyPatch,
    campaign_title: str = "Foltyn Clipping",
    decision_kind: str = "won",
) -> None:
    """Resolve other case(s) on the stand-in site in Done while keeping aimed_case_id
    pending in Waiting, run real follow_outcomes, and verify this clip's appeal is untouched.

    Always includes both an Approved and a Rejected Done case for other_case_ids (adding
    a second distinct distractor if only one was supplied) so one browser pass verifies
    that neither a win nor a loss on another case alters this clip's appeal.
    """
    resolved_ids = list(other_case_ids)
    if len(resolved_ids) == 1:
        resolved_ids.append("dead0099" if resolved_ids[0] != "dead0099" else "dead0088")

    cases: list[SupportCase] = []
    for idx, oc in enumerate(resolved_ids):
        is_win = (decision_kind == "won") if idx % 2 == 0 else (decision_kind != "won")
        cases.append(
            SupportCase(
                case_id=oc,
                campaign_title=campaign_title,
                clip_title=f"Other Clip {idx}",
                tab="Done",
                phase="Approved" if is_win else "Rejected",
                status_text="Approved" if is_win else "Rejected",
                decision_text=(
                    "Your appeal approved and rejection overturned."
                    if is_win
                    else "Appeal denied. The original rejection stands."
                ),
                appealed="2026-12-27",
                show_appeal_form=False,
            )
        )
    if aimed_case_id is not None:
        cases.append(
            SupportCase(
                case_id=aimed_case_id,
                campaign_title=campaign_title,
                clip_title="Clutch Highlight",
                tab="Waiting",
                phase="In review",
                status_text="Appeal submitted",
                decision_text="Case under review by support team.",
                appealed="2026-12-28",
                show_appeal_form=False,
            )
        )

    site.support_cases = cases
    site.support_post_submit_mode = "normal"
    site.support_show_sidebar_case_ids = True

    with patch_appeal_browser(monkeypatch, site):
        out = appeal.follow_outcomes(conn, cfg, now=NOW + timedelta(hours=4))

    assert out["won"] == 0, f"Outcome for another case wrongly marked {sub_id} won: {out}"
    assert out["lost"] == 0, f"Outcome for another case wrongly marked {sub_id} lost: {out}"

    after = dict(conn.execute("SELECT * FROM appeals WHERE submission_id=?", (sub_id,)).fetchone())
    assert after["state"] == expected_state, (
        f"Outcome reading for {resolved_ids} mutated {sub_id} state from {expected_state!r} to {after['state']!r}"
    )
    assert after["case_id"] == expected_case_id, (
        f"Outcome reading for {resolved_ids} mutated {sub_id} case_id from {expected_case_id!r} to {after['case_id']!r}"
    )
    assert after["outcome"] in (None, "pending"), (
        f"Outcome reading for {resolved_ids} set final outcome={after['outcome']!r} on {sub_id}"
    )
    assert after["outcome_at"] is None, (
        f"Outcome reading for {resolved_ids} set outcome_at={after['outcome_at']!r} on {sub_id}"
    )
    assert after["sent_at"] == expected_sent_at

    # Listing still shows the exact stored state and case number
    listed = _cli_appeal_list_json(cfg, monkeypatch)
    item = next(x for x in listed if x["submission_id"] == sub_id)
    assert item["state"] == expected_state
    assert item["case_id"] == expected_case_id
    assert item["outcome"] in (None, "pending")


def _worker_env(home: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["AUTOCLIP_HOME"] = str(home)
    env["PYTHONPATH"] = f"{AUTOCLIP_ROOT / 'src'}:{AUTOCLIP_ROOT}:{AUTOCLIP_ROOT / 'tests'}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _write_restart_worker(tmp_path: Path) -> Path:
    script = tmp_path / "stored_case_worker.py"
    script.write_text(
        "import io, json, sys\n"
        "from contextlib import redirect_stdout\n"
        "from datetime import datetime\n"
        "from pathlib import Path\n"
        "from autoclip import appeal, cli, db\n"
        "from autoclip.config import load as load_cfg\n"
        "from appeal_site_kit import install_appeal_browser_for_port\n"
        "action = sys.argv[1]\n"
        "home = Path(sys.argv[2])\n"
        "port = int(sys.argv[3])\n"
        "sub_id = sys.argv[4]\n"
        "now = datetime.fromisoformat(sys.argv[5])\n"
        "out_file = Path(sys.argv[6])\n"
        "install_appeal_browser_for_port(port)\n"
        "cfg = load_cfg(home)\n"
        "if action == 'cli_send':\n"
        "    buf = io.StringIO()\n"
        "    with redirect_stdout(buf):\n"
        "        rc = cli.main(['appeal', 'send', sub_id, '--json'])\n"
        "    out_file.write_text(json.dumps({'rc': rc, 'stdout': buf.getvalue()}), encoding='utf-8')\n"
        "elif action == 'cli_list':\n"
        "    buf = io.StringIO()\n"
        "    with redirect_stdout(buf):\n"
        "        rc = cli.main(['appeal', 'list', '--json'])\n"
        "    out_file.write_text(json.dumps({'rc': rc, 'items': json.loads(buf.getvalue())}), encoding='utf-8')\n"
        "elif action == 'loop':\n"
        "    conn = db.connect(cfg)\n"
        "    try:\n"
        "        res = appeal.run_stage(\n"
        "            conn, cfg, now=now,\n"
        "            outcome_reader=lambda *_a, **_k: {'outcome': 'pending'},\n"
        "            notifier=lambda *_a, **_k: None,\n"
        "        )\n"
        "        out_file.write_text(json.dumps(res), encoding='utf-8')\n"
        "    finally:\n"
        "        conn.close()\n"
        "elif action == 'follow':\n"
        "    conn = db.connect(cfg)\n"
        "    try:\n"
        "        res = appeal.follow_outcomes(conn, cfg, now=now)\n"
        "        row = dict(conn.execute('SELECT * FROM appeals WHERE submission_id=?', (sub_id,)).fetchone())\n"
        "        out_file.write_text(json.dumps({'follow': res, 'row': row}), encoding='utf-8')\n"
        "    finally:\n"
        "        conn.close()\n"
        "else:\n"
        "    raise ValueError(action)\n",
        encoding="utf-8",
    )
    return script


def _wait_flag(flag_path: Path, proc: subprocess.Popen[str], timeout_s: float = 45.0) -> bool:
    end = time.monotonic() + timeout_s
    while not flag_path.exists() and time.monotonic() < end:
        if proc.poll() is not None:
            return False
        time.sleep(0.04)
    return flag_path.exists()


# ---------------------------------------------------------------------------
# 1. Page shows the same case after press (8-char display ID and full UUID)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "post_submit_mode,use_full_uuid",
    [
        ("with_date", False),
        ("no_date_status", False),
        ("success_msg_same_case", False),
        ("with_date", True),
    ],
)
def test_stored_case_same_case_after_press(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    post_submit_mode: str,
    use_full_uuid: bool,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    full_id = "11223344-aaaa-bbbb-cccc-ddddeeeeffff"
    aimed_case = full_id if use_full_uuid else "11223344"
    try:
        _seed_prior_resolved(conn)
        _seed_ready_appeal(conn, cfg, sub_id="sub_same", cr_sub_id=full_id, case_id=None)

        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id=aimed_case, campaign_title="Foltyn Clipping")]
            site.support_post_submit_mode = post_submit_mode

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_same", now=NOW)

            assert res["ok"] is True, f"Expected confirmed send for {post_submit_mode}: {res}"
            assert len(site.submissions) == 1
            assert site.submissions[0]["case_id"] == aimed_case

            row = _assert_stored_case_and_listing(
                conn,
                cfg,
                "sub_same",
                expected_state="sent",
                expected_case_id=aimed_case,
                expect_sent_at=True,
                expect_attempted=True,
                monkeypatch=monkeypatch,
            )

            _assert_other_case_outcome_never_changes_appeal(
                conn,
                cfg,
                site,
                "sub_same",
                other_case_ids=["ffff9999"],
                aimed_case_id=aimed_case,
                expected_state="sent",
                expected_case_id=aimed_case,
                expected_sent_at=row["sent_at"],
                monkeypatch=monkeypatch,
                decision_kind="won",
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. Page shows another case after the press
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("prior_case_id", [None, "22334455"])
def test_stored_case_another_case_shown_after_press(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prior_case_id: str | None,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    aimed_case = "22334455"
    other_case = "ffff9999"
    try:
        _seed_prior_resolved(conn)
        _seed_ready_appeal(
            conn,
            cfg,
            sub_id="sub_other_after",
            cr_sub_id=f"{aimed_case}-aaaa-bbbb-cccc-ddddeeeeffff",
            case_id=prior_case_id,
        )

        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id=aimed_case, campaign_title="Foltyn Clipping")]
            site.support_post_submit_mode = "other_case"
            site.support_other_case_id = other_case

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_other_after", now=NOW)

            assert res["ok"] is False, f"AP34 requires unconfirmed result when another case appears: {res}"
            assert len(site.submissions) == 1
            assert site.submissions[0]["case_id"] == aimed_case

            row = _assert_stored_case_and_listing(
                conn,
                cfg,
                "sub_other_after",
                expected_state="send_uncertain",
                expected_case_id=aimed_case,
                expect_sent_at=False,
                expect_attempted=True,
                monkeypatch=monkeypatch,
            )

            _assert_other_case_outcome_never_changes_appeal(
                conn,
                cfg,
                site,
                "sub_other_after",
                other_case_ids=[other_case],
                aimed_case_id=aimed_case,
                expected_state="send_uncertain",
                expected_case_id=aimed_case,
                expected_sent_at=row["sent_at"],
                monkeypatch=monkeypatch,
                decision_kind="won",
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. Page shows several cases (multi-case Inbox, switch to another, and
#    multi-case detail panel after press in both DOM orders)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "post_submit_mode,expect_confirmed",
    [
        ("with_date", True),
        ("other_case", False),
        ("multiple_detail_cases_prepend", False),
        ("multiple_detail_cases_append", False),
    ],
)
def test_stored_case_page_shows_several_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    post_submit_mode: str,
    expect_confirmed: bool,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    aimed_case = "33445566"
    other_a = "aaaa1111"
    other_b = "bbbb2222"
    try:
        _seed_prior_resolved(conn)
        _seed_ready_appeal(
            conn,
            cfg,
            sub_id="sub_several",
            cr_sub_id=f"{aimed_case}-aaaa-bbbb-cccc-ddddeeeeffff",
            case_id=None,
        )

        with _ExtendedAppealSite() as site:
            site.support_cases = [
                SupportCase(case_id=other_a, campaign_title="Foltyn Clipping", clip_title="Other A"),
                SupportCase(case_id=aimed_case, campaign_title="Foltyn Clipping", clip_title="Clutch Highlight"),
                SupportCase(case_id=other_b, campaign_title="Foltyn Clipping", clip_title="Other B"),
            ]
            site.support_show_sidebar_case_ids = True
            site.support_post_submit_mode = post_submit_mode
            site.support_other_case_id = other_b

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_several", now=NOW)

            assert len(site.submissions) == 1
            assert site.submissions[0]["case_id"] == aimed_case
            assert res["ok"] is expect_confirmed, (
                f"Expected ok={expect_confirmed} for multi-case mode={post_submit_mode}, got {res}"
            )

            expected_state = "sent" if expect_confirmed else "send_uncertain"
            row = _assert_stored_case_and_listing(
                conn,
                cfg,
                "sub_several",
                expected_state=expected_state,
                expected_case_id=aimed_case,
                expect_sent_at=expect_confirmed,
                expect_attempted=True,
                monkeypatch=monkeypatch,
            )

            _assert_other_case_outcome_never_changes_appeal(
                conn,
                cfg,
                site,
                "sub_several",
                other_case_ids=[other_a, other_b],
                aimed_case_id=aimed_case,
                expected_state=expected_state,
                expected_case_id=aimed_case,
                expected_sent_at=row["sent_at"],
                monkeypatch=monkeypatch,
                decision_kind="won",
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. Page shows no case at all (after press, and before press)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "post_submit_mode",
    ["unreadable_case", "general_msg", "lost_form", "sign_in"],
)
def test_stored_case_page_shows_no_case_after_press(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    post_submit_mode: str,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    aimed_case = "44556677"
    other_case = "cccc4444"
    try:
        _seed_prior_resolved(conn)
        _seed_ready_appeal(
            conn,
            cfg,
            sub_id="sub_nocase_after",
            cr_sub_id=f"{aimed_case}-aaaa-bbbb-cccc-ddddeeeeffff",
            case_id=None,
        )

        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id=aimed_case, campaign_title="Foltyn Clipping")]
            site.support_post_submit_mode = post_submit_mode

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_nocase_after", now=NOW)

            assert res["ok"] is False, f"AP34 requires unconfirmed outcome for {post_submit_mode}: {res}"
            assert len(site.submissions) == 1
            assert site.submissions[0]["case_id"] == aimed_case

            row = _assert_stored_case_and_listing(
                conn,
                cfg,
                "sub_nocase_after",
                expected_state="send_uncertain",
                expected_case_id=aimed_case,
                expect_sent_at=False,
                expect_attempted=True,
                monkeypatch=monkeypatch,
            )

            _assert_other_case_outcome_never_changes_appeal(
                conn,
                cfg,
                site,
                "sub_nocase_after",
                other_case_ids=[other_case],
                aimed_case_id=aimed_case,
                expected_state="send_uncertain",
                expected_case_id=aimed_case,
                expected_sent_at=row["sent_at"],
                monkeypatch=monkeypatch,
                decision_kind="won",
            )
    finally:
        conn.close()


@pytest.mark.parametrize("prior_case_id", [None, "44550000"])
def test_stored_case_page_shows_no_case_before_press(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prior_case_id: str | None,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_resolved(conn)
        _seed_ready_appeal(
            conn,
            cfg,
            sub_id="sub_empty_inbox",
            cr_sub_id="44550000-aaaa-bbbb-cccc-ddddeeeeffff",
            case_id=prior_case_id,
        )

        with LocalAppealSite() as site:
            site.support_cases = []

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_empty_inbox", now=NOW)

            assert res["ok"] is False
            assert res.get("reason") == "case_unverified"
            assert len(site.submissions) == 0

            row = _assert_stored_case_and_listing(
                conn,
                cfg,
                "sub_empty_inbox",
                expected_state="needs_review",
                expected_case_id=prior_case_id,
                expect_sent_at=False,
                expect_attempted=False,
                monkeypatch=monkeypatch,
            )

            _assert_other_case_outcome_never_changes_appeal(
                conn,
                cfg,
                site,
                "sub_empty_inbox",
                other_case_ids=["dddd4444"],
                aimed_case_id=None,
                expected_state="needs_review",
                expected_case_id=prior_case_id,
                expected_sent_at=row["sent_at"],
                monkeypatch=monkeypatch,
                decision_kind="won",
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. Clip had a known case before the send
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "cr_sub_id,prior_case_id,post_submit_mode,expect_confirmed",
    [
        (None, "55667788", "with_date", True),
        (None, "55667788", "other_case", False),
        (None, "55667788", "unreadable_case", False),
        ("55667788-aaaa-bbbb-cccc-ddddeeeeffff", "55667788", "other_case", False),
        ("55667788-aaaa-bbbb-cccc-ddddeeeeffff", "stale999", "other_case", False),
    ],
)
def test_stored_case_known_case_before_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cr_sub_id: str | None,
    prior_case_id: str,
    post_submit_mode: str,
    expect_confirmed: bool,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    known_case = "55667788"
    other_case = "eeee5555"
    try:
        _seed_prior_resolved(conn)
        _seed_ready_appeal(
            conn,
            cfg,
            sub_id="sub_known",
            cr_sub_id=cr_sub_id,
            case_id=prior_case_id,
        )

        with LocalAppealSite() as site:
            inbox_cases = [
                SupportCase(case_id=other_case, campaign_title="Foltyn Clipping", clip_title="Distractor"),
                SupportCase(case_id=known_case, campaign_title="Foltyn Clipping", clip_title="Clutch Highlight"),
            ]
            if prior_case_id != known_case:
                inbox_cases.insert(
                    0,
                    SupportCase(case_id=prior_case_id, campaign_title="Foltyn Clipping", clip_title="Stale Cached"),
                )
            site.support_cases = inbox_cases
            site.support_post_submit_mode = post_submit_mode
            site.support_other_case_id = other_case

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_known", now=NOW)

            assert len(site.submissions) == 1
            assert site.submissions[0]["case_id"] == known_case
            assert res["ok"] is expect_confirmed

            expected_state = "sent" if expect_confirmed else "send_uncertain"
            row = _assert_stored_case_and_listing(
                conn,
                cfg,
                "sub_known",
                expected_state=expected_state,
                expected_case_id=known_case,
                expect_sent_at=expect_confirmed,
                expect_attempted=True,
                monkeypatch=monkeypatch,
            )

            _assert_other_case_outcome_never_changes_appeal(
                conn,
                cfg,
                site,
                "sub_known",
                other_case_ids=[other_case, prior_case_id] if prior_case_id != known_case else [other_case],
                aimed_case_id=known_case,
                expected_state=expected_state,
                expected_case_id=known_case,
                expected_sent_at=row["sent_at"],
                monkeypatch=monkeypatch,
                decision_kind="won",
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 6. Clip had no stored case before the send and the page offered exactly one
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "post_submit_mode,expect_confirmed",
    [
        ("with_date", True),
        ("other_case", False),
        ("unreadable_case", False),
    ],
)
def test_stored_case_no_prior_case_and_page_offers_exactly_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    post_submit_mode: str,
    expect_confirmed: bool,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    offered_case = "66778899"
    other_case = "ffff6666"
    try:
        _seed_prior_resolved(conn)
        _seed_ready_appeal(
            conn,
            cfg,
            sub_id="sub_none_one",
            cr_sub_id=f"{offered_case}-aaaa-bbbb-cccc-ddddeeeeffff",
            case_id=None,
        )

        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id=offered_case, campaign_title="Foltyn Clipping")]
            site.support_post_submit_mode = post_submit_mode
            site.support_other_case_id = other_case

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_none_one", now=NOW)

            assert len(site.submissions) == 1
            assert site.submissions[0]["case_id"] == offered_case
            assert res["ok"] is expect_confirmed

            expected_state = "sent" if expect_confirmed else "send_uncertain"
            row = _assert_stored_case_and_listing(
                conn,
                cfg,
                "sub_none_one",
                expected_state=expected_state,
                expected_case_id=offered_case,
                expect_sent_at=expect_confirmed,
                expect_attempted=True,
                monkeypatch=monkeypatch,
            )

            _assert_other_case_outcome_never_changes_appeal(
                conn,
                cfg,
                site,
                "sub_none_one",
                other_case_ids=[other_case],
                aimed_case_id=offered_case,
                expected_state=expected_state,
                expected_case_id=offered_case,
                expected_sent_at=row["sent_at"],
                monkeypatch=monkeypatch,
                decision_kind="won",
            )
    finally:
        conn.close()


def test_stored_case_no_identifiers_at_all_single_page_case_refused_per_ap33(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AP33: With neither cr_submission_id nor stored case_id, a single Inbox case
    matching only the campaign title must never be pressed."""
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    try:
        _seed_prior_resolved(conn)
        _seed_ready_appeal(
            conn,
            cfg,
            sub_id="sub_no_ids",
            cr_sub_id=None,
            case_id=None,
        )

        with LocalAppealSite() as site:
            site.support_cases = [SupportCase(case_id="only6666", campaign_title="Foltyn Clipping")]

            with patch_appeal_browser(monkeypatch, site):
                res = appeal.send_appeal(conn, cfg, "sub_no_ids", now=NOW)

            assert res["ok"] is False, f"AP33 violated: pressed with no IDs from title alone: {res}"
            assert res.get("reason") == "case_unverified"
            assert len(site.submissions) == 0

            row = _assert_stored_case_and_listing(
                conn,
                cfg,
                "sub_no_ids",
                expected_state="needs_review",
                expected_case_id=None,
                expect_sent_at=False,
                expect_attempted=False,
                monkeypatch=monkeypatch,
            )

            _assert_other_case_outcome_never_changes_appeal(
                conn,
                cfg,
                site,
                "sub_no_ids",
                other_case_ids=["only6666"],
                aimed_case_id=None,
                expected_state="needs_review",
                expected_case_id=None,
                expected_sent_at=row["sent_at"],
                monkeypatch=monkeypatch,
                decision_kind="won",
            )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 7. Restart after the press (SIGKILL crash right after press, and clean restart)
# ---------------------------------------------------------------------------
def test_stored_case_restart_after_sigkill_right_after_press(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    aimed_case = "77889900"
    other_case = "eeee7777"
    _seed_prior_resolved(conn)
    _seed_ready_appeal(
        conn,
        cfg,
        sub_id="sub_restart_kill",
        cr_sub_id=f"{aimed_case}-aaaa-bbbb-cccc-ddddeeeeffff",
        case_id=None,
    )
    conn.close()

    worker = _write_restart_worker(tmp_path)
    recorded_flag = tmp_path / "post_recorded.flag"
    release_flag = tmp_path / "post_release.flag"
    out_dead = tmp_path / "dead.json"

    with LocalAppealSite() as site:
        site.support_cases = [
            SupportCase(case_id=other_case, campaign_title="Foltyn Clipping", clip_title="Other"),
            SupportCase(case_id=aimed_case, campaign_title="Foltyn Clipping", clip_title="Clutch Highlight"),
        ]
        site.support_post_recorded_flag_path = str(recorded_flag)
        site.support_post_after_wait_file = str(release_flag)

        p1 = subprocess.Popen(
            [
                sys.executable,
                str(worker),
                "cli_send",
                str(cfg.home),
                str(site.port),
                "sub_restart_kill",
                NOW.isoformat(),
                str(out_dead),
            ],
            cwd=str(AUTOCLIP_ROOT),
            env=_worker_env(cfg.home),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            reached = _wait_flag(recorded_flag, p1, timeout_s=60.0)
            assert reached, f"Worker never reached post-press recorded point (exit={p1.poll()})"
            os.killpg(os.getpgid(p1.pid), signal.SIGKILL)
            p1.wait(timeout=15)
        finally:
            release_flag.write_text("1", encoding="utf-8")

        site.support_post_recorded_flag_path = None
        site.support_post_after_wait_file = None
        assert len(site.submissions) == 1
        assert site.submissions[0]["case_id"] == aimed_case

        # Restart in fresh processes: loop + cli_send must NOT resend and must settle on send_uncertain
        for act in ("loop", "cli_send"):
            out_r = tmp_path / f"restart_{act}.json"
            subprocess.run(
                [
                    sys.executable,
                    str(worker),
                    act,
                    str(cfg.home),
                    str(site.port),
                    "sub_restart_kill",
                    (NOW + timedelta(minutes=5)).isoformat(),
                    str(out_r),
                ],
                cwd=str(AUTOCLIP_ROOT),
                env=_worker_env(cfg.home),
                capture_output=True,
                text=True,
                timeout=120,
            )
            assert len(site.submissions) == 1, f"Restart via {act} sent a duplicate appeal!"

        # Check fresh process `autoclip appeal list --json`
        out_list = tmp_path / "restart_list.json"
        pr_list = subprocess.run(
            [
                sys.executable,
                str(worker),
                "cli_list",
                str(cfg.home),
                str(site.port),
                "sub_restart_kill",
                (NOW + timedelta(minutes=6)).isoformat(),
                str(out_list),
            ],
            cwd=str(AUTOCLIP_ROOT),
            env=_worker_env(cfg.home),
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        assert pr_list.returncode == 0
        list_payload = json.loads(out_list.read_text(encoding="utf-8"))
        item = next(x for x in list_payload["items"] if x["submission_id"] == "sub_restart_kill")
        assert item["state"] == "send_uncertain"
        assert item["case_id"] == aimed_case
        assert item["sent_at"] is None
        assert item["send_attempted_at"] is not None

        # Verify SQLite directly and verify real outcome reading for other_case never alters it
        conn_post = db.connect(cfg)
        try:
            row = _assert_stored_case_and_listing(
                conn_post,
                cfg,
                "sub_restart_kill",
                expected_state="send_uncertain",
                expected_case_id=aimed_case,
                expect_sent_at=False,
                expect_attempted=True,
                monkeypatch=monkeypatch,
            )
            _assert_other_case_outcome_never_changes_appeal(
                conn_post,
                cfg,
                site,
                "sub_restart_kill",
                other_case_ids=[other_case],
                aimed_case_id=aimed_case,
                expected_state="send_uncertain",
                expected_case_id=aimed_case,
                expected_sent_at=row["sent_at"],
                monkeypatch=monkeypatch,
                decision_kind="won",
            )
        finally:
            conn_post.close()


@pytest.mark.parametrize(
    "post_submit_mode,expected_state,expect_sent_at",
    [
        ("with_date", "sent", True),
        ("other_case", "send_uncertain", False),
    ],
)
def test_stored_case_clean_process_restart_after_press(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    post_submit_mode: str,
    expected_state: str,
    expect_sent_at: bool,
) -> None:
    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    aimed_case = "88990011"
    other_case = "ffff8888"
    _seed_prior_resolved(conn)
    _seed_ready_appeal(
        conn,
        cfg,
        sub_id="sub_restart_clean",
        cr_sub_id=f"{aimed_case}-aaaa-bbbb-cccc-ddddeeeeffff",
        case_id=None,
    )
    conn.close()

    worker = _write_restart_worker(tmp_path)
    out_send = tmp_path / "send.json"
    out_retry = tmp_path / "retry.json"
    out_list = tmp_path / "list.json"
    out_follow = tmp_path / "follow.json"

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id=aimed_case, campaign_title="Foltyn Clipping")]
        site.support_post_submit_mode = post_submit_mode
        site.support_other_case_id = other_case

        # Process 1: send appeal
        subprocess.run(
            [
                sys.executable,
                str(worker),
                "cli_send",
                str(cfg.home),
                str(site.port),
                "sub_restart_clean",
                NOW.isoformat(),
                str(out_send),
            ],
            cwd=str(AUTOCLIP_ROOT),
            env=_worker_env(cfg.home),
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        assert len(site.submissions) == 1
        assert site.submissions[0]["case_id"] == aimed_case

        # Process 2 (after restart): retry must be blocked and list must keep exact case_id
        subprocess.run(
            [
                sys.executable,
                str(worker),
                "cli_send",
                str(cfg.home),
                str(site.port),
                "sub_restart_clean",
                (NOW + timedelta(minutes=10)).isoformat(),
                str(out_retry),
            ],
            cwd=str(AUTOCLIP_ROOT),
            env=_worker_env(cfg.home),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert len(site.submissions) == 1

        subprocess.run(
            [
                sys.executable,
                str(worker),
                "cli_list",
                str(cfg.home),
                str(site.port),
                "sub_restart_clean",
                (NOW + timedelta(minutes=11)).isoformat(),
                str(out_list),
            ],
            cwd=str(AUTOCLIP_ROOT),
            env=_worker_env(cfg.home),
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        listed = json.loads(out_list.read_text(encoding="utf-8"))["items"]
        item = next(x for x in listed if x["submission_id"] == "sub_restart_clean")
        assert item["state"] == expected_state
        assert item["case_id"] == aimed_case
        assert (item["sent_at"] is not None) is expect_sent_at

        # Process 3 (after restart): outcome reading with other_case Won must never alter our row
        site.support_cases = [
            SupportCase(
                case_id=other_case,
                campaign_title="Foltyn Clipping",
                clip_title="Other Clip",
                tab="Done",
                phase="Approved",
                status_text="Approved",
                decision_text="Your appeal approved and rejection overturned.",
                appealed="2026-12-27",
                show_appeal_form=False,
            ),
            SupportCase(
                case_id=aimed_case,
                campaign_title="Foltyn Clipping",
                clip_title="Clutch Highlight",
                tab="Waiting",
                phase="In review",
                status_text="Appeal submitted",
                decision_text="Case under review by support team.",
                appealed="2026-12-28",
                show_appeal_form=False,
            ),
        ]
        subprocess.run(
            [
                sys.executable,
                str(worker),
                "follow",
                str(cfg.home),
                str(site.port),
                "sub_restart_clean",
                (NOW + timedelta(hours=4)).isoformat(),
                str(out_follow),
            ],
            cwd=str(AUTOCLIP_ROOT),
            env=_worker_env(cfg.home),
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        follow_data = json.loads(out_follow.read_text(encoding="utf-8"))
        assert follow_data["follow"]["won"] == 0
        assert follow_data["follow"]["lost"] == 0
        assert follow_data["row"]["state"] == expected_state
        assert follow_data["row"]["case_id"] == aimed_case
        assert follow_data["row"]["outcome"] in (None, "pending")
        assert follow_data["row"]["outcome_at"] is None

        conn_final = db.connect(cfg)
        try:
            _assert_stored_case_and_listing(
                conn_final,
                cfg,
                "sub_restart_clean",
                expected_state=expected_state,
                expected_case_id=aimed_case,
                expect_sent_at=expect_sent_at,
                expect_attempted=True,
                monkeypatch=monkeypatch,
            )
        finally:
            conn_final.close()


# ---------------------------------------------------------------------------
# 8. Fixed-seed generated-input property test across all page variants
#    Sized to finish in about a minute while covering every page variant.
# ---------------------------------------------------------------------------
def test_stored_case_seeded_property_over_page_variants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rng = random.Random(20261228)

    # 4 generated cases covering every page variant and prior-case shape:
    # - same case confirmed (single offered case with no prior stored case_id)
    # - another case after press (known case, several cases with sidebar IDs)
    # - several cases in detail panel after press (stored case_id only)
    # - no case at all after press (no prior stored case_id, single offered case)
    same_mode = rng.choice(["with_date", "no_date_status", "success_msg_same_case"])
    no_case_mode = rng.choice(["unreadable_case", "general_msg", "lost_form", "sign_in"])
    multi_mode = rng.choice(["multiple_detail_cases_prepend", "multiple_detail_cases_append"])

    scenarios: list[tuple[str, str, str, bool]] = [
        ("cr_only", "single", same_mode, True),
        ("both_known", "several_with_sidebar_ids", "other_case", False),
        ("case_only", "several_no_sidebar_ids", multi_mode, False),
        ("cr_only", "single", no_case_mode, False),
    ]
    rng.shuffle(scenarios)

    cfg = _setup_home(tmp_path)
    conn = db.connect(cfg)
    recorded: list[dict[str, Any]] = []
    try:
        _seed_prior_resolved(conn, days_ago=10)
        with _ExtendedAppealSite() as site:
            with patch_appeal_browser(monkeypatch, site):
                for idx, (prior_kind, layout, post_mode, expect_confirmed) in enumerate(scenarios):
                    aimed_cid = f"{rng.randrange(0x10000000, 0x8FFFFFFF):08x}"
                    other_cid = f"{rng.randrange(0x90000000, 0xEFFFFFFF):08x}"
                    extra_cid = f"{rng.randrange(0xF0000000, 0xFFFFFFFE):08x}"
                    sub_id = f"sub_prop_{idx}"

                    if prior_kind == "cr_only":
                        cr_sub_id = f"{aimed_cid}-1111-2222-3333-444455556666"
                        prior_case_id = None
                    elif prior_kind == "both_known":
                        cr_sub_id = f"{aimed_cid}-1111-2222-3333-444455556666"
                        prior_case_id = aimed_cid
                    else:
                        cr_sub_id = None
                        prior_case_id = aimed_cid

                    _seed_ready_appeal(
                        conn,
                        cfg,
                        sub_id=sub_id,
                        cr_sub_id=cr_sub_id,
                        case_id=prior_case_id,
                        draft=f"Seeded property case {idx}: organic views 94.2% with proof.",
                    )

                    if layout == "single":
                        cases = [SupportCase(case_id=aimed_cid, campaign_title="Foltyn Clipping")]
                        show_sidebar_ids = False
                    else:
                        cases = [
                            SupportCase(case_id=other_cid, campaign_title="Foltyn Clipping", clip_title="Distractor 1"),
                            SupportCase(case_id=aimed_cid, campaign_title="Foltyn Clipping", clip_title="Clutch Highlight"),
                            SupportCase(case_id=extra_cid, campaign_title="Foltyn Clipping", clip_title="Distractor 2"),
                        ]
                        rng.shuffle(cases)
                        show_sidebar_ids = layout == "several_with_sidebar_ids"

                    site.support_cases = cases
                    site.support_show_sidebar_case_ids = show_sidebar_ids
                    site.support_post_submit_mode = post_mode
                    site.support_other_case_id = other_cid
                    before_subs = len(site.submissions)

                    res = appeal.send_appeal(conn, cfg, sub_id, now=NOW + timedelta(days=idx + 1))

                    assert len(site.submissions) == before_subs + 1, (
                        f"Iter {idx} ({prior_kind}/{layout}/{post_mode}) did not submit exactly once: res={res!r}"
                    )
                    assert site.submissions[-1]["case_id"] == aimed_cid
                    assert res["ok"] is expect_confirmed, (
                        f"Iter {idx} ({prior_kind}/{layout}/{post_mode}): expected ok={expect_confirmed}, got {res}"
                    )

                    expected_state = "sent" if expect_confirmed else "send_uncertain"
                    row = _assert_stored_case_and_listing(
                        conn,
                        cfg,
                        sub_id,
                        expected_state=expected_state,
                        expected_case_id=aimed_cid,
                        expect_sent_at=expect_confirmed,
                        expect_attempted=True,
                        monkeypatch=monkeypatch,
                    )
                    recorded.append(
                        {
                            "sub_id": sub_id,
                            "aimed_cid": aimed_cid,
                            "other_cid": other_cid,
                            "extra_cid": extra_cid,
                            "expected_state": expected_state,
                            "sent_at": row["sent_at"],
                        }
                    )

                # Resolve all other_cid / extra_cid cases in Done (half Approved, half Rejected)
                # while keeping every aimed_cid pending in Waiting, then run real follow_outcomes.
                follow_cases: list[SupportCase] = []
                for i, rec in enumerate(recorded):
                    is_win = (i % 2 == 0)
                    follow_cases.append(
                        SupportCase(
                            case_id=rec["other_cid"],
                            campaign_title="Foltyn Clipping",
                            clip_title=f"Other Done {i}",
                            tab="Done",
                            phase="Approved" if is_win else "Rejected",
                            status_text="Approved" if is_win else "Rejected",
                            decision_text=(
                                "Your appeal approved and rejection overturned."
                                if is_win
                                else "Appeal denied. The original rejection stands."
                            ),
                            appealed="2026-12-27",
                            show_appeal_form=False,
                        )
                    )
                    follow_cases.append(
                        SupportCase(
                            case_id=rec["aimed_cid"],
                            campaign_title="Foltyn Clipping",
                            clip_title=f"Aimed Waiting {i}",
                            tab="Waiting",
                            phase="In review",
                            status_text="Appeal submitted",
                            decision_text="Case under review by support team.",
                            appealed="2026-12-28",
                            show_appeal_form=False,
                        )
                    )
                site.support_cases = follow_cases
                site.support_post_submit_mode = "normal"
                site.support_show_sidebar_case_ids = True

                out = appeal.follow_outcomes(conn, cfg, now=NOW + timedelta(days=6))
                assert out["won"] == 0, f"Other-case Done outcome wrongly marked a clip won: {out}"
                assert out["lost"] == 0, f"Other-case Done outcome wrongly marked a clip lost: {out}"

                listed = _cli_appeal_list_json(cfg, monkeypatch)
                by_id = {x["submission_id"]: x for x in listed}
                for rec in recorded:
                    after = dict(
                        conn.execute("SELECT * FROM appeals WHERE submission_id=?", (rec["sub_id"],)).fetchone()
                    )
                    assert after["state"] == rec["expected_state"]
                    assert after["case_id"] == rec["aimed_cid"]
                    assert after["outcome"] in (None, "pending")
                    assert after["outcome_at"] is None
                    assert after["sent_at"] == rec["sent_at"]
                    item = by_id[rec["sub_id"]]
                    assert item["state"] == rec["expected_state"]
                    assert item["case_id"] == rec["aimed_cid"]
                    assert item["outcome"] in (None, "pending")
    finally:
        conn.close()
