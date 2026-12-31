"""Bot-side wire contract tests for `python -m autoclip app ...`.

Spawns real bot subprocesses against fresh isolated temporary home folders (no network,
no browser, never touching the owner's real home folder) and checks:
  1. CLI parser verb/flag completeness and rejection of unknown verbs/flags.
  2. Empty-home and populated small-business JSON field/type contracts.
  3. Cross-process persistence for every mutating app verb.
  4. Refusals (out-of-range limits with no half-save, closed campaign, duplicate queue,
     missing file, wrong wipe confirmation).
  5. Appeal draft editing and cross-process persistence (`appeal-draft-set`).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from autoclip import appbridge, appdata, db, memberrules, unpaid
from autoclip.config import load
from autoclip.types import Campaign, ClipRecord

# Capture real subprocess.run at import time before conftest guards patch subprocess.
REAL_POPEN = subprocess.Popen
BOT_SRC = str(Path(__file__).resolve().parents[1] / "src")
REAL_USER_HOME = Path.home()


def _snapshot_real_home() -> dict[str, Any]:
    snap: dict[str, Any] = {}
    for name in (".autoclip", ".publikclip"):
        p = REAL_USER_HOME / name
        if not p.exists():
            snap[name] = None
        else:
            st = p.stat()
            children = sorted(x.name for x in p.iterdir()) if p.is_dir() else []
            snap[name] = (st.st_mtime_ns, children)
    return snap


def _bot_env(tmp_path: Path) -> dict[str, str]:
    ac = tmp_path / "autoclip-home"
    pk = tmp_path / "publikclip-home"
    fh = tmp_path / "fake-home"
    for d in (ac, pk, fh):
        d.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": BOT_SRC,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "AUTOCLIP_HOME": str(ac),
        "PUBLIKCLIP_HOME": str(pk),
        "HOME": str(fh),
        "AUTOCLIP_NO_SYNC": "1",
        "TZ": "UTC",
    })
    return env


def _ask(env: dict[str, str], *args: str) -> dict[str, Any]:
    with REAL_POPEN(
        [sys.executable, "-m", "autoclip", "app", *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as proc:
        stdout, stderr = proc.communicate(timeout=25)
    for line in stdout.splitlines():
        s = line.strip()
        if s.startswith("{"):
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                return parsed
    raise AssertionError(f"No JSON object on stdout for {args}: rc={proc.returncode} err={stderr!r}")


def _write_mp4(path: Path, tag: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + tag * 64)
    return path


def _write_real_mp4(path: Path) -> Path:
    """Generate a tiny real H.264/AAC MP4 via REAL_POPEN so ffprobe/ffmpeg decode succeeds."""
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required on PATH for clip-queue real-video contract test"
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=2:duration=18",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=18",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-g", "4", "-movflags", "+faststart",
        "-c:a", "aac", "-b:a", "32k", "-shortest",
        str(path),
    ]
    with REAL_POPEN(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        _, stderr = proc.communicate(timeout=60)
    assert proc.returncode == 0, f"ffmpeg failed generating fixture: {stderr}"
    return path


def _seed_cmd(home: Path, *args: str) -> dict[str, Any]:
    out = appbridge.dispatch(load(home), list(args))
    assert out.get("ok") is True, f"seed {args} failed: {out}"
    return out


def _seed_business(tmp_path: Path) -> tuple[dict[str, str], dict[str, Any]]:
    env = _bot_env(tmp_path)
    home = Path(env["AUTOCLIP_HOME"])
    pk_home = Path(env["PUBLIKCLIP_HOME"])
    now = datetime.now(timezone.utc)
    iso = lambda dt: dt.isoformat(timespec="seconds")

    a_yt = _seed_cmd(home, "account-add", "--platform", "youtube", "--handle", "@studio.daily",
                "--channel-id", "UCaaaaaaaaaaaaaaaaaaaaaa")["account"]["id"]
    a_ig = _seed_cmd(home, "account-add", "--platform", "instagram", "--handle", "@clips.forge")["account"]["id"]
    a_tt = _seed_cmd(home, "account-add", "--platform", "tiktok", "--handle", "@tok.pulse")["account"]["id"]
    a_blk = _seed_cmd(home, "account-add", "--platform", "instagram", "--handle", "@ig.backup")["account"]["id"]
    a_off = _seed_cmd(home, "account-add", "--platform", "youtube", "--handle", "@yt.archive",
                 "--channel-id", "UCbbbbbbbbbbbbbbbbbbbbbb")["account"]["id"]

    _seed_cmd(home, "account-set", "--id", a_yt, "--active", "true", "--posting", "true")
    _seed_cmd(home, "account-set", "--id", a_ig, "--active", "true", "--posting", "false")
    _seed_cmd(home, "account-set", "--id", a_tt, "--active", "true", "--posting", "false")
    _seed_cmd(home, "account-set", "--id", a_blk, "--active", "true", "--posting", "true")
    _seed_cmd(home, "account-set", "--id", a_off, "--active", "false", "--posting", "false")
    _seed_cmd(home, "set-llm", "--engine", "publik")
    _seed_cmd(home, "limits-set", "--posting-hours", "09:00-22:00", "--paid-per-day", "2",
         "--min-gap-minutes", "20", "--disk-cap-gb", "25", "--hold-new-clips", "false")
    _seed_cmd(home, "appeals-settings-set", "--mode", "ask", "--about", "Small family podcast studio")

    cfg = load(home)
    for aid in (a_yt, a_ig, a_tt, a_blk):
        acct = cfg.account(aid)
        if acct and acct.profile_dir:
            d = home / str(acct.profile_dir) / "Default"
            d.mkdir(parents=True, exist_ok=True)
            (d / "Preferences").write_text("{}", encoding="utf-8")

    conn = db.connect(cfg)
    try:
        for aid, st, seen, age_h in (
            (a_yt, "connected", "@studio.daily", 0.2),
            (a_ig, "connected", "@clips.forge", 0.2),
            (a_tt, "sign_in_again", None, 0.2),
            (a_blk, "connected", "@ig.backup", 3.0),
        ):
            db.kv_set(conn, f"{db.ACCOUNT_CHECK_PREFIX}{aid}", json.dumps({
                "state": st, "handle_seen": seen,
                "why": "Session expired" if st == "sign_in_again" else None,
                "checked_at": iso(now - timedelta(hours=age_h)),
            }))
        db.record_event(conn, a_blk, "action_block", "Temporary rate limit", ts=now - timedelta(minutes=10))

        ends_ok = iso(now + timedelta(days=20))
        ends_old = iso(now - timedelta(days=5))
        c_joined = Campaign(
            id="camp-joined-cr", source="contentrewards", title="Creator Podcast Season 4",
            url="https://www.contentrewards.com/c/camp-joined-cr",
            platforms=["youtube", "instagram", "tiktok"],
            cpm_by_platform={"youtube": 2.5, "instagram": 3.5, "tiktok": 2.0},
            min_views=5000, max_payout_per_clip=500.0, ends_at=ends_ok, status="joined",
            brief_text="Include #ad in caption",
        )
        c_open = Campaign(
            id="camp-open-clipster", source="clipster", title="Morning Tech Show",
            url="https://clipster.gg/campaigns/morning-tech",
            platforms=["youtube", "instagram", "tiktok"],
            cpm_by_platform={"youtube": 4.0, "instagram": 4.5, "tiktok": 3.0},
            min_views=3000, max_payout_per_clip=400.0, ends_at=ends_ok, status="open",
            brief_text="Include #ad",
        )
        c_paused = Campaign(
            id="camp-paused-cr", source="contentrewards", title="Gaming Live Highlights",
            url="https://www.contentrewards.com/c/camp-paused-cr",
            platforms=["youtube", "instagram"],
            cpm_by_platform={"youtube": 2.0, "instagram": 2.5},
            min_views=2000, max_payout_per_clip=200.0, ends_at=ends_ok, status="joined",
            brief_text="Include #ad",
        )
        c_closed = Campaign(
            id="camp-closed-cr", source="contentrewards", title="Winter Finale Promo",
            url="https://www.contentrewards.com/c/camp-closed-cr",
            platforms=["youtube", "instagram"],
            cpm_by_platform={"youtube": 1.5, "instagram": 1.8},
            min_views=2000, max_payout_per_clip=150.0, ends_at=ends_old, status="done",
            brief_text="Include #ad",
        )
        for c in (c_joined, c_open, c_paused, c_closed):
            db.save_campaign(conn, c, status=c.status)
        memberrules.store(conn, c_joined.id, "Include #ad in caption.", now - timedelta(hours=2))
        memberrules.store(conn, c_paused.id, "Include #ad in caption.", now - timedelta(hours=2))
        db.set_paused_flag(conn, c_paused.id, "Budget paused by brand", now=now - timedelta(hours=1))

        for jroot in (home / "clip_jobs" / "job-wire-1", pk_home / "jobs" / "job-wire-1"):
            jroot.mkdir(parents=True, exist_ok=True)
            sv = _write_mp4(jroot / "source.mp4", b"src1")
            (jroot / "manifest.json").write_text(json.dumps({"job_id": "job-wire-1"}), encoding="utf-8")
            (jroot / "ingest.json").write_text(json.dumps({"media_path": str(sv)}), encoding="utf-8")
        db.record_bot_job(conn, "job-wire-1", created_at=iso(now - timedelta(hours=5)))

        def add_clip(cid: str, camp_id: str, status: str, title: str, job_id: str | None = None, cidx: int | None = None) -> Path:
            p = home / "clips" / camp_id / f"{cid}.mp4"
            _write_mp4(p, cid.encode("utf-8"))
            db.save_clip(conn, ClipRecord(
                id=cid, campaign_id=camp_id, source_sha256=f"sha-{cid}", path=str(p),
                duration_s=28.0, score=82.0, best_platform="youtube",
                title=title, caption_text=f"{title} #ad", job_id=job_id, clip_index=cidx,
            ), status=status)
            return p

        add_clip("clip-ready-1", c_joined.id, "ready", "Host talks about focus", "job-wire-1", 0)
        add_clip("clip-held-1", c_joined.id, "excluded", "Check audio levels")
        db.kv_set(conn, f"{db.CLIP_HOLD_PREFIX}clip-held-1", json.dumps({"reason": "review", "ts": iso(now), "by": "user"}))
        add_clip("clip-failed-1", c_joined.id, "failed", "Timed out once")
        conn.execute(
            "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,error,posted_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("clip-failed-1", a_yt, "youtube", "idem-f1", "failed", "", "Timeout", iso(now - timedelta(hours=2))),
        )
        add_clip("clip-paid-1", c_joined.id, "posted", "Best studio mic setup")
        cur = conn.execute(
            "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,verified_public,posted_at) "
            "VALUES(?,?,?,?,?,?,1,?)",
            ("clip-paid-1", a_yt, "youtube", "idem-p1", "published", "https://www.youtube.com/shorts/paid1", iso(now - timedelta(days=3))),
        )
        sub_p = db.insert_submission(
            conn, post_id=cur.lastrowid, campaign_id=c_joined.id, status="paid",
            marketplace_ref="ref-p1", submitted_at=iso(now - timedelta(days=3)),
            cr_status="paid", cr_submission_id="cr-p1", submission_id="sub-p1",
        )
        db.update_submission_sync(conn, sub_p.id, status="paid", cr_status="paid", cr_views=12500,
                                  accrued_gross_usd=27.5, accrued_net_usd=24.5, paid_usd=24.5, payout_status="paid")

        add_clip("clip-unpaid-1", unpaid.CAMPAIGN_ID, "posted", "Behind the scenes")
        conn.execute(
            "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,verified_public,posted_at) "
            "VALUES(?,?,?,?,?,?,1,?)",
            ("clip-unpaid-1", a_yt, "youtube", "idem-u1", "published", "https://www.youtube.com/shorts/unp1", iso(now - timedelta(days=1))),
        )

        add_clip("clip-rej-1", c_joined.id, "posted", "Founder Q and A")
        cur_r = conn.execute(
            "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,verified_public,posted_at) "
            "VALUES(?,?,?,?,?,?,1,?)",
            ("clip-rej-1", a_yt, "youtube", "idem-r1", "published", "https://www.youtube.com/shorts/rej1", iso(now - timedelta(days=2))),
        )
        sub_r = db.insert_submission(
            conn, post_id=cur_r.lastrowid, campaign_id=c_joined.id, status="rejected",
            marketplace_ref="ref-r1", submitted_at=iso(now - timedelta(days=2)),
            cr_status="rejected", cr_submission_id="cr-r1", submission_id="sub-appeal-1",
        )
        db.update_submission_sync(conn, sub_r.id, status="rejected", cr_status="rejected", cr_views=8400, rejection_note="Low engagement")
        ev_dir = home / "appeals" / "sub-appeal-1"
        ev_dir.mkdir(parents=True, exist_ok=True)
        ev_png = ev_dir / "overview.png"
        ev_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        conn.execute(
            """INSERT INTO appeals(
                 submission_id, cr_submission_id, post_id, campaign_id, account_id,
                 platform, clip_title, rejection_note, category, rejected_at, deadline_at,
                 state, verdict, reasons_json, next_time, draft, evidence_dir,
                 pictures_json, files_json, organic_proven, created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "sub-appeal-1", "cr-r1", cur_r.lastrowid, c_joined.id, a_yt, "youtube",
                "Founder Q and A", "Low engagement", "fake_views",
                iso(now - timedelta(hours=12)), iso(now + timedelta(days=5)),
                "ready", "strong", json.dumps(["92% organic Shorts feed"]),
                "Keep captions clear.", "Original appeal draft.", str(ev_dir),
                json.dumps([str(ev_png)]),
                json.dumps([{"kind": "picture", "path": str(ev_png), "name": ev_png.name}]),
                1, iso(now - timedelta(hours=11)), iso(now - timedelta(hours=10)),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    local_mp4 = _write_real_mp4(tmp_path / "render.mp4")
    missing_mp4 = tmp_path / "missing.mp4"
    return env, {
        "accounts": {"yt": a_yt, "ig": a_ig, "tt": a_tt, "blk": a_blk, "off": a_off},
        "campaigns": {"joined": c_joined.id, "open": c_open.id, "paused": c_paused.id, "closed": c_closed.id},
        "files": {"local": str(local_mp4), "missing": str(missing_mp4)},
    }


def test_parser_completeness_and_unknown_command_rejection(tmp_path: Path) -> None:
    before = _snapshot_real_home()
    p = appbridge._build_app_parser()
    sub = next(a for a in p._actions if hasattr(a, "choices") and isinstance(a.choices, dict))
    verbs = set(sub.choices.keys())
    expected_verbs = {
        "status", "next", "setup-state", "browser-status", "browser-install",
        "account-add", "account-connect", "account-check", "account-set", "account-remove", "account-resume",
        "account-refresh-handle",
        "account-signin-start", "account-signin-status", "account-signin-pick", "account-signin-cancel",
        "connect-run-start", "connect-run-status", "connect-run-stop", "connect-signin-control",
        "bot-start", "bot-stop", "bot-pause", "bot-resume", "set-llm",
        "clip-set", "clip-job", "clip-queue",
        "campaign-set", "campaign-joined", "campaign-brief", "campaign-brief-approve",
        "campaign-add", "campaign-end", "campaign-handed-in",
        "source-add", "source-check", "source-remove",
        "marketplaces-get", "marketplaces-set", "connection-self-confirm", "topics-set",
        "other-computer-status", "other-computer-set", "other-computer-clear", "other-computer-move-here",
        "review-list", "review-approve", "review-skip", "review-undo",
        "review-manual-post", "review-manual-record", "review-mode-set",
        "views-list", "views-refresh", "views-refresh-status",
        "profit-get", "profit-set",
        "caption-get", "caption-set", "post-now",
        "appeals-list", "appeal-show", "appeal-send", "appeal-skip", "appeal-draft-set", "appeals-settings-set",
        "limits-get", "limits-set",
        "adlabel-status", "adlabel-fix",
        "clean-preview", "clean-run", "wipe",
    }
    assert verbs == expected_verbs

    env = _bot_env(tmp_path)
    unk = _ask(env, "totally-unknown-verb")
    assert unk["ok"] is False and unk["code"] == "bad_args"
    bad_flag = _ask(env, "status", "--made-up-flag")
    assert bad_flag["ok"] is False and bad_flag["code"] == "bad_args"

    src_file = tmp_path / "wire-source.mp4"
    src_file.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    sc = _ask(env, "source-check", "--url", str(src_file))
    assert sc["ok"] is True and sc["platform"] == "local" and sc["url"] == str(src_file)
    sa = _ask(env, "source-add", "--campaign-id", "camp-wire-src", "--url", str(src_file))
    assert sa["ok"] is True and sa["campaign_id"] == "camp-wire-src" and str(src_file) in sa["sources"]
    sr = _ask(env, "source-remove", "--campaign-id", "camp-wire-src", "--url", str(src_file))
    assert sr["ok"] is True and sr["campaign_id"] == "camp-wire-src" and str(src_file) not in sr["sources"]

    csc_on = _ask(env, "connection-self-confirm", "--name", "clipping", "--confirmed", "true")
    assert csc_on["ok"] is True
    assert csc_on["connection"]["marketplace"] == "clipping"
    assert csc_on["connection"]["status"] == "self_reported"
    assert csc_on["connection"]["last_connected_at"] is None
    csc_off = _ask(env, "connection-self-confirm", "--name", "clipping", "--confirmed", "false")
    assert csc_off["ok"] is True
    assert csc_off["connection"]["marketplace"] == "clipping"
    assert csc_off["connection"]["status"] == "not_connected"
    assert csc_off["connection"]["last_connected_at"] is None
    for bad_args in (
        ("connection-self-confirm", "--name", "clipping"),
        ("connection-self-confirm", "--confirmed", "true"),
        ("connection-self-confirm", "--name", "clipping", "--confirmed", "true", "--made-up-flag"),
        ("connection-self-confirm", "--name", "clipping", "--confirmed", "maybe"),
    ):
        bad_csc = _ask(env, *bad_args)
        assert bad_csc["ok"] is False and bad_csc["code"] == "bad_args", (bad_args, bad_csc)

    assert _snapshot_real_home() == before


def test_empty_home_json_contracts(tmp_path: Path) -> None:
    before = _snapshot_real_home()
    env = _bot_env(tmp_path)

    st = _ask(env, "status")
    assert st["ok"] is True
    assert isinstance(st["bot"], dict) and isinstance(st["accounts"], list) and st["accounts"] == []
    assert isinstance(st["paused_by_hand"], bool)
    assert isinstance(st["appeals_settings"], dict)

    lim = _ask(env, "limits-get")
    assert lim["ok"] is True
    assert isinstance(lim["posting_hours"], str)
    assert 1 <= lim["paid_per_day"] <= 2
    assert 5 <= lim["min_gap_minutes"] <= 180
    assert 1 <= lim["disk_cap_gb"] <= 500
    assert isinstance(lim["hold_new_clips"], bool)

    prof = _ask(env, "profit-get")
    assert prof["ok"] is True and prof["profiles"] == ["max", "steady", "bold", "wins"]

    ap = _ask(env, "appeals-list")
    assert ap["ok"] is True and ap["items"] == [] and ap["total"] == 0

    ad = _ask(env, "adlabel-status")
    assert ad["ok"] is True and isinstance(ad["total"], int)

    cl = _ask(env, "clean-preview")
    assert cl["ok"] is True and cl["dry_run"] is True and cl["file_count"] == 0

    assert _snapshot_real_home() == before


def test_populated_business_mutations_persist_across_processes_and_refusals(tmp_path: Path) -> None:
    before = _snapshot_real_home()
    env, biz = _seed_business(tmp_path)

    # 1. Account states and account-resume
    st0 = _ask(env, "status")
    states = {a["id"]: a["state"] for a in st0["accounts"]}
    assert set(states.values()) == {"connected", "sign_in_again", "blocked", "paused"}
    assert _ask(env, "account-resume", "--id", biz["accounts"]["blk"])["ok"] is True
    st1 = _ask(env, "status")
    assert next(a for a in st1["accounts"] if a["id"] == biz["accounts"]["blk"])["state"] != "blocked"

    # 2. Bot pause / resume
    assert _ask(env, "bot-pause")["ok"] is True
    assert _ask(env, "status")["paused_by_hand"] is True
    assert _ask(env, "bot-resume")["ok"] is True
    assert _ask(env, "status")["paused_by_hand"] is False

    # 3. Profit and campaigns (campaign-joined, skip, work)
    assert _ask(env, "profit-set", "--profile", "steady", "--enabled", "false")["ok"] is True
    prof = _ask(env, "profit-get")
    assert prof["profile"] == "steady" and prof["enabled"] is False
    assert _ask(env, "campaign-joined", "--id", biz["campaigns"]["open"])["ok"] is True
    assert _ask(env, "campaign-set", "--id", biz["campaigns"]["joined"], "--action", "skip")["ok"] is True
    assert _ask(env, "campaign-set", "--id", biz["campaigns"]["joined"], "--action", "work")["ok"] is True

    # 4. Clips and captions
    assert _ask(env, "clip-set", "--id", "clip-held-1", "--action", "approve")["ok"] is True
    assert _ask(env, "clip-set", "--id", "clip-failed-1", "--action", "retry")["ok"] is True
    assert _ask(env, "clip-job", "--id", "clip-ready-1")["ok"] is True
    assert _ask(env, "caption-set", "--id", "clip-ready-1", "--title", "Custom T", "--caption", "Custom C #ad")["ok"] is True
    cap = _ask(env, "caption-get", "--id", "clip-ready-1")
    assert cap["exact"] is True and cap["title"] == "Custom T" and cap["caption"] == "Custom C #ad"
    assert _ask(env, "caption-set", "--id", "clip-ready-1", "--clear")["ok"] is True
    assert _ask(env, "caption-get", "--id", "clip-ready-1")["exact"] is False

    # 5. Refusals: limits out of range (no half-save), closed campaign, missing file, duplicate queue, bad wipe confirm
    lim_before = _ask(env, "limits-get")
    assert _ask(env, "limits-set", "--paid-per-day", "99", "--disk-cap-gb", "88")["ok"] is False
    lim_after = _ask(env, "limits-get")
    assert lim_after["paid_per_day"] == lim_before["paid_per_day"]
    assert lim_after["disk_cap_gb"] == lim_before["disk_cap_gb"]

    # Closed campaign is refused BEFORE checking for a render proof (no .evidence.json next to local yet).
    local_file = Path(biz["files"]["local"])
    assert not local_file.with_suffix(".evidence.json").exists()
    closed_q = _ask(env, "clip-queue", "--file", biz["files"]["local"], "--account", biz["accounts"]["yt"],
                    "--campaign", biz["campaigns"]["closed"])
    assert closed_q["ok"] is False and closed_q["code"] == "campaign_closed"

    gone_q = _ask(env, "clip-queue", "--file", biz["files"]["missing"], "--account", biz["accounts"]["yt"],
                  "--campaign", biz["campaigns"]["joined"])
    assert gone_q["ok"] is False and gone_q["code"] == "file_missing"

    no_proof_q = _ask(env, "clip-queue", "--file", biz["files"]["local"], "--account", biz["accounts"]["yt"],
                      "--campaign", biz["campaigns"]["joined"])
    assert no_proof_q["ok"] is False and no_proof_q["code"] == "render_proof_missing"

    # AB25: good clip-queue carries a render proof with matching SHA-256 and a visible added layer.
    import hashlib as _hashlib

    local_sha = _hashlib.sha256(local_file.read_bytes()).hexdigest()
    local_file.with_suffix(".evidence.json").write_text(json.dumps({
        "clip_sha256": local_sha,
        "layers": [
            {
                "type": "text_info",
                "name": "hook_overlay",
                "role": "hook_overlay",
                "adds_info": True,
                "start_s": 0.0,
                "end_s": 2.4,
                "text": "Why this matters",
            }
        ],
    }), encoding="utf-8")

    ok_q = _ask(env, "clip-queue", "--file", biz["files"]["local"], "--account", biz["accounts"]["yt"],
                "--campaign", biz["campaigns"]["joined"])
    assert ok_q["ok"] is True
    dup_q = _ask(env, "clip-queue", "--file", biz["files"]["local"], "--account", biz["accounts"]["yt"],
                 "--campaign", biz["campaigns"]["joined"])
    assert dup_q["ok"] is False and dup_q["code"] == "already_queued"

    bad_wipe = _ask(env, "wipe", "--confirm", "NOPE")
    assert bad_wipe["ok"] is False and bad_wipe["code"] == "confirm_required"

    # 6. Appeal skip, clean-run, and wipe
    assert _ask(env, "appeal-skip", "--id", "sub-appeal-1")["ok"] is True
    assert _ask(env, "appeal-show", "--id", "sub-appeal-1")["appeal"]["state"] == "skipped"
    assert _ask(env, "clean-run")["ok"] is True
    assert _ask(env, "wipe", "--confirm", "DELETE")["ok"] is True
    assert _ask(env, "status")["accounts"] == []

    assert _snapshot_real_home() == before


def test_appeal_draft_set_saves_and_persists(tmp_path: Path) -> None:
    """Appeal draft edits via `appeal-draft-set` succeed and persist in a fresh process."""
    before = _snapshot_real_home()
    env, _ = _seed_business(tmp_path)
    res = _ask(env, "appeal-draft-set", "--id", "sub-appeal-1", "--text", "Updated organic appeal draft.")
    assert res["ok"] is True, f"appeal-draft-set failed: {res}"
    assert res["appeal"]["draft"] == "Updated organic appeal draft."
    fresh = _ask(env, "appeal-show", "--id", "sub-appeal-1")
    assert fresh["ok"] is True and fresh["appeal"]["draft"] == "Updated organic appeal draft."
    assert _snapshot_real_home() == before


def test_campaign_brief_and_approve_wire_contract_and_persistence(tmp_path: Path) -> None:
    """`campaign-brief` and `campaign-brief-approve` return expected JSON and persist approvals across processes."""
    from autoclip import clipsterbrief

    before = _snapshot_real_home()
    env = _bot_env(tmp_path)
    cfg = load(home=Path(env["AUTOCLIP_HOME"]))
    conn = db.connect(cfg)
    try:
        snap = clipsterbrief.snapshot(
            [
                clipsterbrief.row("do", "Keep clips 20 to 45 seconds"),
                clipsterbrief.row("do", "You MUST include a mystery hand gesture in every frame"),
            ],
            complete=True,
        )
        camp = Campaign(
            id="clipster-wire-0001",
            source="clipster",
            url="https://www.clipster.com/discover?type=clipping&openedCampaignId=11111111-2222-4333-8444-555555555555",
            title="Wire Brief Campaign",
            platforms=["instagram"],
            cpm_by_platform={"instagram": 2.0},
            score=75.0,
            status="joined",
            score_factors={"clipster_brief": snap},
        )
        db.save_campaign(conn, camp, status="joined")
    finally:
        conn.close()

    missing = _ask(env, "campaign-brief", "--id", "no-such-campaign")
    assert missing["ok"] is False

    shown = _ask(env, "campaign-brief", "--id", "clipster-wire-0001")
    assert shown["ok"] is True, shown
    assert shown["campaign_id"] == "clipster-wire-0001"
    assert isinstance(shown["revision"], str) and len(shown["revision"]) >= 16
    assert shown["blocker"]
    assert len(shown["stops"]) == 1 and shown["stops"][0]["row"] == 2 and shown["stops"][0]["approvable"] is True

    wrong_rev = _ask(
        env, "campaign-brief-approve",
        "--id", "clipster-wire-0001",
        "--revision", "deadbeef" * 8,
        "--row", "2",
    )
    assert wrong_rev["ok"] is False

    approved = _ask(
        env, "campaign-brief-approve",
        "--id", "clipster-wire-0001",
        "--revision", shown["revision"],
        "--row", "2",
    )
    assert approved["ok"] is True, approved
    assert approved["stops"] == []
    assert approved["blocker"] in ("", None)

    reloaded = _ask(env, "campaign-brief", "--id", "clipster-wire-0001")
    assert reloaded["ok"] is True
    assert reloaded["revision"] == shown["revision"]
    assert reloaded["stops"] == []
    assert reloaded["blocker"] in ("", None)
    assert _snapshot_real_home() == before
