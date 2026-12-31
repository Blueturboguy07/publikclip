"""Independent rule tests for sending appeals in real headless Chromium (AP1, AP2, AP7, AP8, AP9, proof-pages).

Drives real patchright/Chromium against LocalAppealSite (a local HTTP server implementing
Content Rewards Support with maxlength=500, counter 500/500, 5-file cap refusing a 6th file,
"Start appeal" button, and "Appealed: Not yet"). Every test verifies authoritative server state.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from autoclip import appeal, db
from autoclip.config import Account, Config
from autoclip.types import Campaign
from appeal_site_kit import LocalAppealSite, SupportCase, patch_appeal_browser


@pytest.fixture(autouse=True)
def guards():
    """Override conftest's guard: real headless Chromium needs subprocess and loopback sockets."""
    yield


NOW = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)


def _cfg(tmp_path: Path, appeal_settings: dict | None = None) -> Config:
    home = tmp_path / "home"
    cr_prof = home / "profiles" / "marketplace_contentrewards"
    cr_prof.mkdir(parents=True, exist_ok=True)
    cfg = Config(
        home=home,
        data_dir=tmp_path / "data",
        accounts=[
            Account(
                id="yt_send",
                platform="youtube",
                handle="@ytsend",
                profile_dir=home / "profiles" / "yt_send",
                niche="gaming",
                active=True,
            )
        ],
        settings={"appeals": dict(appeal_settings or {"mode": "auto"})},
    )
    cfg.ensure_dirs()
    cr_prof = home / "profiles" / "contentrewards"
    cr_prof.mkdir(parents=True, exist_ok=True)
    cfg.settings["marketplace_profile_dir"] = str(cr_prof)
    return cfg


def _make_evidence_files(tmp_path: Path, count: int = 2, *, sub_id: str = "sub_s1") -> list[dict]:
    ev_dir = tmp_path / "home" / "appeals" / sub_id
    ev_dir.mkdir(parents=True, exist_ok=True)
    files: list[dict] = []
    pdf = ev_dir / "studio_all_clips.pdf"
    pdf.write_bytes(b"%PDF-1.4\n1 0 obj <<>> endobj\ntrailer <<>>\n%%EOF\n")
    files.append({"kind": "studio_pdf", "path": str(pdf), "bytes": pdf.stat().st_size})
    for i in range(1, count):
        p = ev_dir / f"shot{i}.png"
        p.write_bytes(f"PNGDATA-{i}-".encode("utf-8") * 40)
        files.append({"kind": "screenshot", "path": str(p), "bytes": p.stat().st_size})
    return files


def _seed_ready_appeal(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    sub_id: str = "sub_s1",
    cr_sub_id: str = "a1b2c3d4-9999-0000-1111-222233334444",
    campaign_id: str = "camp_s1",
    campaign_title: str = "Foltyn Clipping",
    draft: str = "Views are 29,400 with 94.2% Shorts feed traffic in YouTube Studio. Evidence attached in studio_all_clips.pdf.",
    files: list[dict] | None = None,
    verdict: str = "strong",
    organic_proven: int = 1,
    org_verified: int = 0,
    deadline_at: datetime | None = None,
    state: str = "needs_review",
) -> Path:
    camp = Campaign(
        id=campaign_id,
        source="contentrewards",
        url=f"https://contentrewards.com/c/{campaign_id}",
        title=campaign_title,
        brief_text="Post gameplay highlights.",
        score_factors={"inputs": {"org_verified": bool(org_verified)}},
        status="joined",
        platforms=["youtube"],
    )
    db.upsert_campaign(conn, camp)
    clip_id = f"clip_{sub_id}"
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, path, json, status) VALUES (?,?,?,?,?)",
        (clip_id, campaign_id, f"{clip_id}.mp4", json.dumps({"caption": "Highlight #ad", "title": "Highlight"}), "posted"),
    )
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, post_url, status, posted_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (clip_id, "yt_send", "youtube", f"idem-{sub_id}", f"https://www.youtube.com/shorts/Snd{sub_id[-6:]:0<8}", "published", (NOW - timedelta(days=5)).isoformat()),
    )
    post_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO submissions(id, cr_submission_id, post_id, campaign_id, status, cr_status, rejection_note, cr_reviewed_at, cr_views, cr_likes, cr_comments) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            cr_sub_id,
            post_id,
            campaign_id,
            "submitted",
            "rejected",
            "Low engagement / suspected botted views",
            (NOW - timedelta(days=2)).isoformat(),
            29400,
            82,
            5,
        ),
    )
    ev_dir = cfg.appeals_dir / sub_id
    ev_dir.mkdir(parents=True, exist_ok=True)
    if organic_proven:
        studio_data = {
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
    else:
        studio_data = {}
    (ev_dir / "evidence.json").write_text(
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
                    "studio_analytics": studio_data,
                    "rules": {"campaign_page_text": "Post gameplay highlights.", "linked_doc_text": ""},
                    "clip": {"caption": "Highlight #ad", "title": "Highlight", "hashtags": ["#ad"], "paid_label": False},
                }
            }
        ),
        encoding="utf-8",
    )
    dl = (deadline_at or (NOW + timedelta(days=28))).isoformat()
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, cr_submission_id, post_id, campaign_id, account_id, platform, clip_title, "
        "rejection_note, category, rejected_at, deadline_at, org_verified, case_id, state, verdict, "
        "draft, evidence_dir, files_json, organic_proven, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            sub_id,
            cr_sub_id,
            post_id,
            campaign_id,
            "yt_send",
            "youtube",
            "Highlight",
            "Low engagement / suspected botted views",
            "engagement",
            (NOW - timedelta(days=2)).isoformat(),
            dl,
            org_verified,
            cr_sub_id[:8],
            state,
            verdict,
            draft,
            str(ev_dir),
            json.dumps(files or []),
            organic_proven,
            NOW.isoformat(),
            NOW.isoformat(),
        ),
    )
    conn.commit()
    return ev_dir


def _seed_prior_sent(conn: sqlite3.Connection, *, sent_at: datetime, sub_id: str = "sub_prev") -> None:
    ts = sent_at.isoformat()
    conn.execute(
        "INSERT INTO appeals("
        "submission_id, campaign_id, account_id, platform, category, state, verdict, "
        "organic_proven, sent_at, send_attempted_at, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (sub_id, "camp_prev", "yt_send", "youtube", "engagement", "sent", "strong", 1, ts, ts, ts, ts),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Happy path: real headless Chromium submits right case, right files, exact text, once
# ---------------------------------------------------------------------------
def test_send_happy_path_verifies_server_state_case_files_and_single_submission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    files = _make_evidence_files(tmp_path, count=3)
    draft = (
        "Measured YouTube Studio analytics show 29,400 views with 94.2% Shorts feed traffic. "
        "Attached: studio_all_clips.pdf, shot1.png, shot2.png."
    )
    assert len(draft) <= 500
    ev_dir = _seed_ready_appeal(conn, cfg, draft=draft, files=files)

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping", appealed="Not yet")]
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW)

        assert res["ok"] is True, f"send_appeal failed: {res}"
        assert len(site.submissions) == 1
        sub = site.submissions[0]
        assert sub["case_id"] == "a1b2c3d4"
        assert sub["text"] == draft
        expected_hashes = {
            Path(f["path"]).name: hashlib.sha256(Path(f["path"]).read_bytes()).hexdigest()
            for f in files
        }
        got_hashes = {f["name"]: f["sha256"] for f in sub["files"]}
        assert got_hashes == expected_hashes

        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row["state"] == "sent"
        assert row["send_attempted_at"] is not None
        assert row["sent_at"] is not None
        assert (ev_dir / "send_intent.json").is_file()

        # Second run MUST be refused and server count stays 1
        with patch_appeal_browser(monkeypatch, site):
            res2 = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW + timedelta(minutes=5))
        assert res2["ok"] is False
        assert len(site.submissions) == 1
    conn.close()


# ---------------------------------------------------------------------------
# AP8: Crash between stored intention and click -> send_uncertain, 0 sent, second run refused
# ---------------------------------------------------------------------------
def test_crash_between_stored_intention_and_click_blocks_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    files = _make_evidence_files(tmp_path, count=2)
    ev_dir = _seed_ready_appeal(conn, cfg, files=files)

    observed_before_crash: list[tuple[str, str | None, bool]] = []

    def real_sender_crashing_after_intent(ctx, draft_txt, ufiles, before_click):
        def _crash_after_commit(details):
            before_click(details)
            r = conn.execute("SELECT state, send_attempted_at FROM appeals WHERE submission_id='sub_s1'").fetchone()
            observed_before_crash.append((r["state"], r["send_attempted_at"], (ev_dir / "send_intent.json").is_file()))
            raise RuntimeError("simulated crash right after intent commit, before click")

        return appeal.submit_appeal_in_browser(cfg, ctx, draft_txt, ufiles, before_final_click=_crash_after_commit)

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW, sender=real_sender_crashing_after_intent)

        assert res["ok"] is False
        assert observed_before_crash == [("sending", observed_before_crash[0][1], True)]
        assert observed_before_crash[0][1] is not None
        assert len(site.submissions) == 0, "Crash occurred before click; server must have 0 submissions"

        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row["state"] == "send_uncertain"

        # Second run MUST refuse to send
        with patch_appeal_browser(monkeypatch, site):
            res2 = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW + timedelta(minutes=2))
        assert res2["ok"] is False
        assert len(site.submissions) == 0
    conn.close()


# ---------------------------------------------------------------------------
# AP8: Crash AFTER click -> server received 1, DB send_uncertain, second run refuses duplicate
# ---------------------------------------------------------------------------
def test_crash_after_click_leaves_single_submission_and_blocks_second_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    files = _make_evidence_files(tmp_path, count=2)
    _seed_ready_appeal(conn, cfg, files=files)

    def real_sender_crashing_after_click(ctx, draft_txt, ufiles, before_click):
        res = appeal.submit_appeal_in_browser(cfg, ctx, draft_txt, ufiles, before_final_click=before_click)
        assert res.get("clicked") is True
        raise RuntimeError("simulated power loss immediately after Start appeal click")

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW, sender=real_sender_crashing_after_click)

        assert res["ok"] is False
        assert len(site.submissions) == 1
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row["state"] == "send_uncertain"
        assert row["send_attempted_at"] is not None

        # Second run MUST NOT submit a duplicate
        with patch_appeal_browser(monkeypatch, site):
            res2 = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW + timedelta(minutes=2))
        assert res2["ok"] is False
        assert len(site.submissions) == 1
    conn.close()


# ---------------------------------------------------------------------------
# AP1/AP8/AP25: Two real processes at once -> at most ONE appeal reaches server
# ---------------------------------------------------------------------------
def test_two_concurrent_runs_send_at_most_one_appeal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn_seed = db.connect(cfg)
    files = _make_evidence_files(tmp_path, count=1)
    _seed_ready_appeal(conn_seed, cfg, files=files)
    conn_seed.close()

    # Give each OS process its own Chrome profile dir so browser SingletonLock does not
    # mask an application-level lock race in send_appeal (AP25).
    prof_a = tmp_path / "prof_a"
    prof_b = tmp_path / "prof_b"
    prof_a.mkdir()
    prof_b.mkdir()
    first_get_flag = tmp_path / "first_get.flag"

    worker_script = tmp_path / "run_send_worker.py"
    worker_script.write_text(
        "import json, sys\n"
        "from datetime import datetime\n"
        "from pathlib import Path\n"
        "from autoclip import appeal, db\n"
        "from autoclip.config import Account, Config\n"
        "from appeal_site_kit import install_appeal_browser_for_port\n"
        "home = Path(sys.argv[1])\n"
        "data_dir = Path(sys.argv[2])\n"
        "prof_dir = Path(sys.argv[3])\n"
        "port = int(sys.argv[4])\n"
        "now = datetime.fromisoformat(sys.argv[5])\n"
        "out_file = Path(sys.argv[6])\n"
        "install_appeal_browser_for_port(port)\n"
        "w_cfg = Config(\n"
        "    home=home,\n"
        "    data_dir=data_dir,\n"
        "    accounts=[Account(id='yt_send', platform='youtube', handle='@ytsend',\n"
        "                      profile_dir=home / 'profiles' / 'yt_send', niche='gaming', active=True)],\n"
        "    settings={'appeals': {'mode': 'auto'}, 'marketplace_profile_dir': str(prof_dir)},\n"
        ")\n"
        "w_conn = db.connect(w_cfg)\n"
        "try:\n"
        "    res = appeal.send_appeal(w_conn, w_cfg, 'sub_s1', now=now)\n"
        "    out_file.write_text(json.dumps(res), encoding='utf-8')\n"
        "finally:\n"
        "    w_conn.close()\n",
        encoding="utf-8",
    )

    autoclip_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    pp_parts = [str(autoclip_root / "src"), str(autoclip_root), str(autoclip_root / "tests")]
    if env.get("PYTHONPATH"):
        pp_parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pp_parts)

    out_a = tmp_path / "res_a.json"
    out_b = tmp_path / "res_b.json"

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        site.support_first_get_flag_path = str(first_get_flag)
        # Hold Process A's GET /support while it holds the AP25 lock (before before_final_click)
        site.support_get_delay_s = 2.0
        site.support_submit_delay_s = 0.3

        cmd_a = [sys.executable, str(worker_script), str(cfg.home), str(cfg.data_dir), str(prof_a), str(site.port), NOW.isoformat(), str(out_a)]
        cmd_b = [sys.executable, str(worker_script), str(cfg.home), str(cfg.data_dir), str(prof_b), str(site.port), NOW.isoformat(), str(out_b)]

        p_a = subprocess.Popen(cmd_a, cwd=str(autoclip_root), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            # Wait until Process A has entered Chromium and hit GET /support (holding AP25 lock)
            deadline = time.monotonic() + 20.0
            while not first_get_flag.exists() and time.monotonic() < deadline:
                if p_a.poll() is not None:
                    break
                time.sleep(0.05)

            # Launch Process B while Process A is actively in-flight holding the AP25 lock
            p_b = subprocess.Popen(cmd_b, cwd=str(autoclip_root), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                stdout_b, stderr_b = p_b.communicate(timeout=45)
            except Exception:
                p_b.kill()
                raise
            stdout_a, stderr_a = p_a.communicate(timeout=45)
        except Exception:
            p_a.kill()
            raise

        assert p_a.returncode == 0, f"Process A crashed: stdout={stdout_a!r} stderr={stderr_a!r}"
        assert p_b.returncode == 0, f"Process B crashed: stdout={stdout_b!r} stderr={stderr_b!r}"
        res_a = json.loads(out_a.read_text(encoding="utf-8"))
        res_b = json.loads(out_b.read_text(encoding="utf-8"))
        results = [res_a, res_b]
        assert sum(1 for r in results if r.get("ok") is True) == 1, f"Expected exactly 1 winner, got {results}"
        assert sum(1 for r in results if r.get("ok") is False) == 1, f"Expected exactly 1 blocked loser, got {results}"
        assert any(r.get("reason") == "send_in_progress" for r in results), (
            f"AP25 violated: second live process was not stopped by the send lock: {results}"
        )
        assert len(site.submissions) == 1, (
            f"Two concurrent processes submitted {len(site.submissions)} appeals instead of 1!"
        )
        conn_check = db.connect(cfg)
        try:
            row = dict(conn_check.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
            assert row["state"] == "sent"
            assert row["case_id"] == "a1b2c3d4"
        finally:
            conn_check.close()


# ---------------------------------------------------------------------------
# AP8: Another case opened (Case ID mismatch) -> stops without clicking
# ---------------------------------------------------------------------------
def test_wrong_case_opened_stops_without_clicking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    files = _make_evidence_files(tmp_path, count=1)
    _seed_ready_appeal(conn, cfg, cr_sub_id="a1b2c3d4-1111-2222-3333-444455556666", files=files)

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        site.support_opened_case_id_override = "deadbeef"
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW)

        assert res["ok"] is False
        assert len(site.submissions) == 0
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row["state"] == "needs_review"
        assert row["send_attempted_at"] is None
    conn.close()


# ---------------------------------------------------------------------------
# AP8: Form changed (missing heading, notice, textarea, file input, button, or disabled button)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "mutation_attr,mutation_val",
    [
        ("support_show_heading", False),
        ("support_show_one_time_notice", False),
        ("support_show_textarea", False),
        ("support_show_file_input", False),
        ("support_show_start_button", False),
        ("support_start_button_disabled", True),
    ],
)
def test_form_changed_stops_without_clicking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation_attr: str,
    mutation_val: bool,
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    files = _make_evidence_files(tmp_path, count=1)
    _seed_ready_appeal(conn, cfg, files=files)

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        setattr(site, mutation_attr, mutation_val)
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW)

        assert res["ok"] is False, f"Expected failure when {mutation_attr}={mutation_val}"
        assert len(site.submissions) == 0
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row["state"] == "needs_review"
        assert row["send_attempted_at"] is None
    conn.close()


# ---------------------------------------------------------------------------
# AP8: Security check and login redirect -> stops without clicking
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("kind", ["login_redirect", "security_check"])
def test_security_check_and_login_redirect_stop_without_clicking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    files = _make_evidence_files(tmp_path, count=1)
    _seed_ready_appeal(conn, cfg, files=files)

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        if kind == "login_redirect":
            site.support_redirect_login = True
        else:
            site.support_security_check = True
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW)

        assert res["ok"] is False
        assert len(site.submissions) == 0
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row["state"] == "needs_review"
        assert row["send_attempted_at"] is None
    conn.close()


# ---------------------------------------------------------------------------
# Waiting for branch proof-pages:
# Text cut silently by maxlength=500 -> read back textarea and leave WITHOUT sending.
# File refused / dropped (or 6th file refused) -> read back files and leave WITHOUT sending.
# ---------------------------------------------------------------------------
def test_proof_pages_text_cut_by_page_leaves_without_sending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    files = _make_evidence_files(tmp_path, count=1)
    # 580-char draft exceeds the real Content Rewards textarea maxlength=500;
    # the stand-in page silently cuts it to 500 chars and shows "500/500".
    long_draft = " ".join(["Measured YouTube Studio analytics confirm 94.2% organic Shorts feed views."] * 8)
    assert len(long_draft) > 500
    _seed_ready_appeal(conn, cfg, draft=long_draft, files=files)

    with LocalAppealSite() as site:
        site.support_maxlength = 500
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW)

        assert res["ok"] is False, "send_appeal must fail when page silently cuts appeal text at 500 chars"
        assert len(site.submissions) == 0, (
            f"send_appeal submitted truncated text ({len(site.submissions[0]['text'])} chars) instead of leaving without sending!"
        )
    conn.close()


def test_proof_pages_incomplete_or_refused_file_leaves_without_sending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    files = _make_evidence_files(tmp_path, count=3)
    _seed_ready_appeal(conn, cfg, files=files)

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        # Stand-in page refuses/drops one of the files (leaving only 2 of 3 attached)
        site.support_drop_file_names = {"shot2.png"}
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW)

        assert res["ok"] is False, "send_appeal must fail when the page drops or refuses an uploaded file"
        assert len(site.submissions) == 0, "send_appeal clicked Start appeal even though an attached file was missing!"
    conn.close()


def test_proof_pages_sixth_file_refused_by_page_leaves_without_sending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    # 6 files: real page accepts max 5 and refuses the 6th
    files = _make_evidence_files(tmp_path, count=6)
    assert len(files) == 6
    _seed_ready_appeal(conn, cfg, files=files)

    with LocalAppealSite() as site:
        site.support_max_files = 5
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW)

        assert res["ok"] is False
        assert len(site.submissions) == 0
    conn.close()


# ---------------------------------------------------------------------------
# AP1, AP2, AP9: First appeal ever, one per day over midnight, deadline, modes
# ---------------------------------------------------------------------------
def test_first_appeal_ever_stays_in_needs_review_and_never_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path, {"mode": "auto"})
    conn = db.connect(cfg)
    files = _make_evidence_files(tmp_path, count=1)
    _seed_ready_appeal(conn, cfg, files=files, state="needs_review")

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.run_stage(conn, cfg, now=NOW, notifier=lambda *a, **k: None)

        assert res["sent"] == 0
        assert len(site.submissions) == 0
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row["state"] == "needs_review"
    conn.close()


def test_one_per_day_limit_enforced_across_midnight_and_lifts_after_24h(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path, {"mode": "auto", "max_per_day": 1})
    conn = db.connect(cfg)
    # Prior appeal sent at 23:30 UTC on Dec 26
    sent_2330 = datetime(2026, 12, 26, 23, 30, 0, tzinfo=timezone.utc)
    _seed_prior_sent(conn, sent_at=sent_2330)
    files = _make_evidence_files(tmp_path, count=1)
    _seed_ready_appeal(conn, cfg, files=files, state="needs_review")

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]

        # 00:30 UTC on Dec 27 (new calendar day, only 1h after 23:30) -> STILL blocked!
        after_midnight = datetime(2026, 12, 27, 0, 30, 0, tzinfo=timezone.utc)
        with patch_appeal_browser(monkeypatch, site):
            r_mid = appeal.run_stage(conn, cfg, now=after_midnight, notifier=lambda *a, **k: None)
        assert r_mid["sent"] == 0
        assert len(site.submissions) == 0

        # 23:31 UTC on Dec 27 (> 24h after 23:30 on Dec 26) -> allowed and sends!
        next_day_24h = datetime(2026, 12, 27, 23, 31, 0, tzinfo=timezone.utc)
        with patch_appeal_browser(monkeypatch, site):
            r_ok = appeal.run_stage(conn, cfg, now=next_day_24h, notifier=lambda *a, **k: None)
        assert r_ok["sent"] == 1
        assert len(site.submissions) == 1
    conn.close()


def test_past_30_day_deadline_refused_without_opening_or_sending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path, {"mode": "auto"})
    conn = db.connect(cfg)
    _seed_prior_sent(conn, sent_at=NOW - timedelta(days=3))
    files = _make_evidence_files(tmp_path, count=1)
    _seed_ready_appeal(conn, cfg, files=files, deadline_at=NOW - timedelta(seconds=1))

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW)

        assert res["ok"] is False
        assert "deadline" in res["error"].lower()
        assert len(site.submissions) == 0
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row["state"] == "expired"
    conn.close()


@pytest.mark.parametrize(
    ("raw_mode", "expect_effective_mode", "expect_sent"),
    [
        ("off", "off", 0),
        ("ask", "ask", 0),
        ("auto", "auto", 1),
        ("turbo_unknown", "ask", 0),
        ("", "ask", 0),
    ],
)
def test_modes_off_ask_auto_and_unknown_value(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw_mode: str,
    expect_effective_mode: str,
    expect_sent: int,
) -> None:
    cfg = _cfg(tmp_path, {"mode": raw_mode})
    assert appeal.get_settings(cfg).mode == expect_effective_mode
    conn = db.connect(cfg)
    _seed_prior_sent(conn, sent_at=NOW - timedelta(days=3))
    files = _make_evidence_files(tmp_path, count=1)
    _seed_ready_appeal(conn, cfg, files=files, state="needs_review")

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping")]
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.run_stage(conn, cfg, now=NOW, notifier=lambda *a, **k: None)

        assert res["mode"] == expect_effective_mode
        assert res["sent"] == expect_sent
        assert len(site.submissions) == expect_sent
    conn.close()


# ---------------------------------------------------------------------------
# AP23: Appealed != "Not yet", JS silent read-back truncation (reason='text_cut', expected/actual lengths),
#       and accept attribute mismatch all leave WITHOUT sending in needs_review.
# ---------------------------------------------------------------------------
def test_ap23_already_appealed_case_stops_without_clicking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    files = _make_evidence_files(tmp_path, count=1)
    _seed_ready_appeal(conn, cfg, files=files)

    with LocalAppealSite() as site:
        site.support_cases = [
            SupportCase(
                case_id="a1b2c3d4",
                campaign_title="Foltyn Clipping",
                appealed="2026-12-26",
                show_appeal_form=True,
            )
        ]
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW)

        assert res["ok"] is False
        assert res.get("reason") == "already_appealed"
        assert len(site.submissions) == 0
        launches_after_first = len(site.launch_kwargs)
        assert launches_after_first == 1

        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row["state"] == "sent"
        assert row["sent_at"] is None
        assert row["send_attempted_at"] is None

        # A second send of the same clip opens no browser (normal or forced)
        with patch_appeal_browser(monkeypatch, site):
            res2 = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW + timedelta(hours=1))
            res3 = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW + timedelta(hours=2), force=True)

        assert res2["ok"] is False
        assert res3["ok"] is False
        assert len(site.launch_kwargs) == launches_after_first
        assert len(site.submissions) == 0

        # Outcome reading still follows the row while Waiting and when Done
        site.support_cases[0].tab = "Waiting"
        site.support_cases[0].phase = "In review"
        site.support_cases[0].status_text = "Appeal received"
        with patch_appeal_browser(monkeypatch, site):
            out_wait = appeal.follow_outcomes(conn, cfg, now=NOW + timedelta(hours=3))
        assert out_wait["won"] == 0
        assert out_wait["lost"] == 0
        row_wait = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row_wait["state"] == "sent"
        assert row_wait["phase"] == "In review"

        site.support_cases[0].tab = "Done"
        site.support_cases[0].phase = "Approved"
        site.support_cases[0].status_text = "Approved"
        site.support_cases[0].decision_text = "Your appeal was approved and payout was restored."
        with patch_appeal_browser(monkeypatch, site):
            out_done = appeal.follow_outcomes(conn, cfg, now=NOW + timedelta(hours=6))
        assert out_done["won"] == 1
        row_done = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row_done["state"] == "won"
        assert row_done["outcome"] == "won"
    conn.close()


def test_ap23_js_silent_truncation_read_back_returns_text_cut_with_lengths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    files = _make_evidence_files(tmp_path, count=1)
    draft = "Measured YouTube Studio analytics confirm 29,400 views and 94.2% organic Shorts feed traffic with steady viewer retention across the full clip."
    assert 120 < len(draft) <= 500
    _seed_ready_appeal(conn, cfg, draft=draft, files=files)

    with LocalAppealSite() as site:
        # Page omits maxlength attr so pre-check cannot see it, then JS silently slices input to 80 chars!
        site.support_omit_maxlength_attr = True
        site.support_maxlength = 80
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping", appealed="Not yet")]
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW)

        assert res["ok"] is False
        assert res.get("reason") == "text_cut"
        assert res.get("expected_len") == len(draft)
        assert res.get("actual_len") == 80
        assert len(site.submissions) == 0
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row["state"] == "needs_review"
        assert row["send_attempted_at"] is None
    conn.close()


def test_ap23_disallowed_file_extension_vs_accept_attribute_leaves_without_sending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert appeal.file_matches_accept(Path("proof.pdf"), "image/*,video/*,.pdf") is True
    assert appeal.file_matches_accept(Path("shot.png"), "image/*,video/*,.pdf") is True
    assert appeal.file_matches_accept(Path("clip.mp4"), "image/*,video/*,.pdf") is True
    assert appeal.file_matches_accept(Path("notes.txt"), "image/*,video/*,.pdf") is False
    assert appeal.file_matches_accept(Path("script.exe"), "image/*,video/*,.pdf") is False

    cfg = _cfg(tmp_path)
    conn = db.connect(cfg)
    bad_dir = cfg.appeals_dir / "sub_s1"
    bad_dir.mkdir(parents=True, exist_ok=True)
    bad_file = bad_dir / "notes.txt"
    bad_file.write_text("plain text not accepted", encoding="utf-8")
    _seed_ready_appeal(
        conn,
        cfg,
        files=[{"kind": "screenshot", "path": str(bad_file), "bytes": bad_file.stat().st_size}],
    )

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping", appealed="Not yet")]
        with patch_appeal_browser(monkeypatch, site):
            res = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW)

        assert res["ok"] is False
        assert len(site.submissions) == 0
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row["state"] == "needs_review"
    conn.close()


# ---------------------------------------------------------------------------
# AP1/AP29: After record-sent, neither loop nor person can send in real browser
# ---------------------------------------------------------------------------
def test_after_record_sent_real_browser_neither_loop_nor_person_can_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path, appeal_settings={"mode": "auto", "max_per_day": 5})
    conn = db.connect(cfg)
    _seed_prior_sent(conn, sent_at=NOW - timedelta(days=3))
    files = _make_evidence_files(tmp_path, count=1)
    _seed_ready_appeal(conn, cfg, files=files, state="needs_review")

    rec = appeal.record_sent_appeal(
        conn,
        cfg,
        "sub_s1",
        sent_at=(NOW - timedelta(hours=2)).isoformat(),
        case_id="a1b2c3d4",
        now=NOW,
    )
    assert rec["ok"] is True

    with LocalAppealSite() as site:
        site.support_cases = [SupportCase(case_id="a1b2c3d4", campaign_title="Foltyn Clipping", appealed="Not yet")]
        with patch_appeal_browser(monkeypatch, site):
            stage = appeal.run_stage(
                conn,
                cfg,
                now=NOW,
                outcome_reader=lambda _ctx: {"outcome": "pending", "phase": "Waiting"},
                notifier=lambda *_a, **_k: None,
            )
            assert stage["sent"] == 0

            manual = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW)
            assert manual["ok"] is False

            manual_force = appeal.send_appeal(conn, cfg, "sub_s1", now=NOW, force=True)
            assert manual_force["ok"] is False

        assert len(site.submissions) == 0, (
            f"Server received {len(site.submissions)} submissions after record-sent!"
        )
        row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub_s1'").fetchone())
        assert row["state"] == "sent"
        assert row["case_id"] == "a1b2c3d4"
    conn.close()
