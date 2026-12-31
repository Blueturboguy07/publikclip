"""Seed a believable small-business AUTOCLIP_HOME using the bot's public commands and
documented database helpers (`autoclip.db`, `autoclip.types`, `autoclip.config`).

Prints one JSON summary of the created IDs and paths on stdout.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from autoclip import appbridge, appdata, db, memberrules, unpaid
from autoclip.config import load
from autoclip.types import Campaign, ClipRecord


def _run_app(*args: str) -> dict:
    import contextlib, io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        from autoclip import cli
        cli.main(["app", *args])
    out = json.loads(buf.getvalue().strip().splitlines()[-1])
    if not out.get("ok"):
        raise RuntimeError(f"autoclip app {args} failed: {out}")
    return out


def _make_profile(home: Path, rel: str) -> Path:
    p = home / rel / "Default"
    p.mkdir(parents=True, exist_ok=True)
    (p / "Preferences").write_text("{}", encoding="utf-8")
    return home / rel


def _write_fake_mp4(path: Path, tag: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Small deterministic non-empty mp4-like bytes with distinct sha256 per tag.
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + tag * 64)
    return path


def _write_studio_mp4_with_proof(path: Path, source_filter: str) -> Path:
    """Create a real probeable MP4 plus its AB25 `<file>.evidence.json` render proof."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg is required on PATH to build real Studio clip wire fixtures")
    proc = subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            source_filter,
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-t",
            "2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed creating Studio fixture {path}: {proc.stderr.strip()}")
    sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    proof = {
        "clip_sha256": sha256,
        "excluded": False,
        "layers": [
            {"type": "captions", "name": "captions", "adds_info": True},
        ],
    }
    path.with_suffix(".evidence.json").write_text(json.dumps(proof), encoding="utf-8")
    return path


def seed() -> dict:
    home = Path(os.environ["AUTOCLIP_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    iso = lambda dt: dt.isoformat(timespec="seconds")

    # 1. Add 5 accounts across 3 platforms via public CLI `account-add` and `account-set`.
    a_yt_main = _run_app(
        "account-add", "--platform", "youtube", "--handle", "@studio.daily",
        "--channel-id", "UCaaaaaaaaaaaaaaaaaaaaaa",
    )["account"]["id"]
    a_ig_main = _run_app(
        "account-add", "--platform", "instagram", "--handle", "@clips.forge",
    )["account"]["id"]
    a_tt_signin = _run_app(
        "account-add", "--platform", "tiktok", "--handle", "@tok.pulse",
    )["account"]["id"]
    a_ig_blocked = _run_app(
        "account-add", "--platform", "instagram", "--handle", "@ig.backup",
    )["account"]["id"]
    a_yt_paused = _run_app(
        "account-add", "--platform", "youtube", "--handle", "@yt.archive",
        "--channel-id", "UCbbbbbbbbbbbbbbbbbbbbbb",
    )["account"]["id"]

    # Configure active/posting states via public CLI.
    _run_app("account-set", "--id", a_yt_main, "--active", "true", "--posting", "true")
    _run_app("account-set", "--id", a_ig_main, "--active", "true", "--posting", "false")
    _run_app("account-set", "--id", a_tt_signin, "--active", "true", "--posting", "false")
    _run_app("account-set", "--id", a_ig_blocked, "--active", "true", "--posting", "true")
    _run_app("account-set", "--id", a_yt_paused, "--active", "false", "--posting", "false")

    # Initial settings via public CLI.
    _run_app("set-llm", "--engine", "publik")
    _run_app(
        "limits-set",
        "--posting-hours", "09:00-22:00",
        "--paid-per-day", "2",
        "--min-gap-minutes", "20",
        "--disk-cap-gb", "25",
        "--hold-new-clips", "false",
    )
    _run_app("appeals-settings-set", "--mode", "ask", "--about", "Small family podcast studio")

    cfg = load(home)
    # Create Chrome profile folders for accounts that have signed in previously.
    for aid in (a_yt_main, a_ig_main, a_tt_signin, a_ig_blocked):
        acct = cfg.account(aid)
        if acct and acct.profile_dir:
            _make_profile(home, str(acct.profile_dir))

    conn = db.connect(cfg)
    try:
        # Mark account check states via documented db.kv_set + db.record_event.
        for aid, st, handle_seen in (
            (a_yt_main, "connected", "@studio.daily"),
            (a_ig_main, "connected", "@clips.forge"),
            (a_tt_signin, "sign_in_again", None),
            (a_ig_blocked, "connected", "@ig.backup"),
        ):
            db.kv_set(
                conn,
                f"{db.ACCOUNT_CHECK_PREFIX}{aid}",
                json.dumps({
                    "state": st,
                    "handle_seen": handle_seen,
                    "why": "Session expired" if st == "sign_in_again" else None,
                    "checked_at": iso(now - timedelta(hours=3) if aid == a_ig_blocked else now - timedelta(minutes=15)),
                }),
            )
        # Put a_ig_blocked into a real blocked window via documented db.record_event.
        db.record_event(
            conn,
            a_ig_blocked,
            "action_block",
            "Temporary rate limit from platform",
            ts=now - timedelta(minutes=10),
        )

        # 2. Campaigns: joined, open (Clipster + Vyro), paused, closed.
        ends_future = iso(now + timedelta(days=20))
        ends_past = iso(now - timedelta(days=5))

        c_joined = Campaign(
            id="camp-joined-cr",
            source="contentrewards",
            title="Creator Podcast Season 4",
            url="https://www.contentrewards.com/c/camp-joined-cr",
            platforms=["youtube", "instagram", "tiktok"],
            cpm_by_platform={"youtube": 2.5, "instagram": 3.5, "tiktok": 2.0},
            min_views=5000,
            max_payout_per_clip=500.0,
            ends_at=ends_future,
            status="joined",
            brief_text="Include #ad in caption",
        )
        c_open_clipster = Campaign(
            id="camp-open-clipster",
            source="clipster",
            title="Morning Tech Show",
            url="https://clipster.gg/campaigns/morning-tech",
            platforms=["youtube", "instagram", "tiktok"],
            cpm_by_platform={"youtube": 4.0, "instagram": 4.5, "tiktok": 3.0},
            min_views=3000,
            max_payout_per_clip=400.0,
            ends_at=ends_future,
            status="open",
            brief_text="Include #ad",
        )
        c_open_vyro = Campaign(
            id="camp-open-vyro",
            source="vyro",
            title="Finance Weekly Clips",
            url="https://vyro.app/campaigns/finance-weekly",
            platforms=["youtube", "instagram"],
            cpm_by_platform={"youtube": 3.0, "instagram": 3.2},
            min_views=4000,
            max_payout_per_clip=300.0,
            ends_at=ends_future,
            status="open",
            brief_text="Include #ad",
        )
        c_paused = Campaign(
            id="camp-paused-cr",
            source="contentrewards",
            title="Gaming Live Highlights",
            url="https://www.contentrewards.com/c/camp-paused-cr",
            platforms=["youtube", "instagram"],
            cpm_by_platform={"youtube": 2.0, "instagram": 2.5},
            min_views=2000,
            max_payout_per_clip=200.0,
            ends_at=ends_future,
            status="joined",
            brief_text="Include #ad",
        )
        c_closed = Campaign(
            id="camp-closed-cr",
            source="contentrewards",
            title="Winter Finale Promo",
            url="https://www.contentrewards.com/c/camp-closed-cr",
            platforms=["youtube", "instagram"],
            cpm_by_platform={"youtube": 1.5, "instagram": 1.8},
            min_views=2000,
            max_payout_per_clip=150.0,
            ends_at=ends_past,
            status="done",
            brief_text="Include #ad",
        )
        for c in (c_joined, c_open_clipster, c_open_vyro, c_paused, c_closed):
            db.save_campaign(conn, c, status=c.status)
        memberrules.store(conn, c_joined.id, "Include #ad in caption.", now - timedelta(hours=2))
        memberrules.store(conn, c_paused.id, "Include #ad in caption.", now - timedelta(hours=2))
        db.set_paused_flag(conn, c_paused.id, "Budget paused by brand", now=now - timedelta(hours=1))

        # 3. Clips: ready (2, one with job_id for editor), held, failed, posted (paid + unknown amount),
        #    unpaid (posted + ready), rejected (2, with waiting appeals).
        clips_dir = home / "clips"

        def make_clip(
            cid: str,
            camp_id: str,
            status: str,
            title: str,
            platform: str = "youtube",
            job_id: str | None = None,
            clip_index: int | None = None,
            file_exists: bool = True,
        ) -> Path:
            p = clips_dir / camp_id / f"{cid}.mp4"
            if file_exists:
                _write_fake_mp4(p, cid.encode("utf-8"))
            rec = ClipRecord(
                id=cid,
                campaign_id=camp_id,
                source_sha256=f"sha-{cid}",
                path=str(p),
                duration_s=28.0,
                score=82.0,
                best_platform=platform,
                title=title,
                caption_text=f"{title} #ad",
                job_id=job_id,
                clip_index=clip_index,
            )
            db.save_clip(conn, rec, status=status)
            return p

        # Editable job folder for clip-ready-1
        pk_home = Path(os.environ.get("PUBLIKCLIP_HOME", str(home.parent / "publikclip-home")))
        for jroot in (home / "clip_jobs" / "job-wire-1", pk_home / "jobs" / "job-wire-1"):
            jroot.mkdir(parents=True, exist_ok=True)
            src_vid = _write_fake_mp4(jroot / "source.mp4", b"source-wire-1")
            (jroot / "manifest.json").write_text(json.dumps({"job_id": "job-wire-1"}), encoding="utf-8")
            (jroot / "ingest.json").write_text(json.dumps({"media_path": str(src_vid), "video_path": str(src_vid), "source_path": str(src_vid)}), encoding="utf-8")
        db.record_bot_job(conn, "job-wire-1", created_at=iso(now - timedelta(hours=5)))

        make_clip("clip-ready-1", c_joined.id, "ready", "Host talks about focus", "youtube", "job-wire-1", 0)
        make_clip("clip-ready-2", c_joined.id, "ready", "Three habits for growth", "instagram")

        # Held clip (saved excluded + clip_hold kv, matching db.save_clip hold-new format)
        make_clip("clip-held-1", c_joined.id, "excluded", "Check audio levels first", "youtube")
        db.kv_set(
            conn,
            f"{db.CLIP_HOLD_PREFIX}clip-held-1",
            json.dumps({"reason": "Held for review", "ts": iso(now - timedelta(hours=3)), "by": "user"}),
        )

        # Failed clip + failed post row
        make_clip("clip-failed-1", c_joined.id, "failed", "Upload timed out once", "youtube")
        conn.execute(
            "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,error,posted_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            ("clip-failed-1", a_yt_main, "youtube", "idem-failed-1", "failed", "", "Network timeout", iso(now - timedelta(hours=4))),
        )

        # Posted + paid clip
        make_clip("clip-posted-paid", c_joined.id, "posted", "Best studio mic setup", "youtube")
        cur = conn.execute(
            "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,verified_public,posted_at) "
            "VALUES(?,?,?,?,?,?,1,?)",
            ("clip-posted-paid", a_yt_main, "youtube", "idem-paid-1", "published",
             "https://www.youtube.com/shorts/paidWire001", iso(now - timedelta(days=3))),
        )
        paid_post_id = cur.lastrowid
        conn.execute(
            "INSERT INTO metrics(post_id,ts,views,likes,comments,source) VALUES(?,?,?,?,?,?)",
            (paid_post_id, iso(now - timedelta(hours=1)), 12500, 410, 22, "wire-seed"),
        )
        sub_paid = db.insert_submission(
            conn,
            post_id=paid_post_id,
            campaign_id=c_joined.id,
            status="paid",
            marketplace_ref="cr-ref-paid-1",
            submitted_at=iso(now - timedelta(days=3)),
            cr_status="paid",
            cr_submission_id="cr-sub-paid-1",
            submission_id="sub-paid-1",
        )
        db.update_submission_sync(
            conn,
            sub_paid.id,
            status="paid",
            cr_status="paid",
            cr_views=12500,
            accrued_gross_usd=27.5,
            accrued_net_usd=24.5,
            paid_usd=24.5,
            payout_status="paid",
        )

        # Posted clip with unknown amount (submitted, no views or net/paid usd known yet)
        make_clip("clip-posted-unknown", c_joined.id, "posted", "Lighting breakdown clip", "instagram")
        cur = conn.execute(
            "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,verified_public,posted_at) "
            "VALUES(?,?,?,?,?,?,1,?)",
            ("clip-posted-unknown", a_ig_main, "instagram", "idem-unk-1", "published",
             "https://www.instagram.com/reel/unkWire001/", iso(now - timedelta(hours=6))),
        )
        unk_post_id = cur.lastrowid
        db.insert_submission(
            conn,
            post_id=unk_post_id,
            campaign_id=c_joined.id,
            status="submitted",
            marketplace_ref="cr-ref-unk-1",
            submitted_at=iso(now - timedelta(hours=6)),
            cr_status="pending",
            cr_submission_id="cr-sub-unk-1",
            submission_id="sub-unk-1",
        )
        conn.execute(
            "UPDATE submissions SET paid_usd=NULL, accrued_gross_usd=NULL, accrued_net_usd=NULL, cr_views=NULL "
            "WHERE id=?",
            ("sub-unk-1",),
        )

        # Unpaid clips: one posted, one ready
        make_clip("clip-unpaid-posted", unpaid.CAMPAIGN_ID, "posted", "Behind the scenes tour", "youtube")
        conn.execute(
            "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,verified_public,posted_at) "
            "VALUES(?,?,?,?,?,?,1,?)",
            ("clip-unpaid-posted", a_yt_main, "youtube", "idem-unpaid-1", "published",
             "https://www.youtube.com/shorts/unpaidWire1", iso(now - timedelta(days=1))),
        )
        make_clip("clip-unpaid-ready", unpaid.CAMPAIGN_ID, unpaid.STATUS, "Channel intro teaser", "youtube")

        # Rejected clips + 2 waiting appeals (one for draft edit + skip, one for send check)
        appeals_root = home / "appeals"
        for idx, (cid, sid, title, note, draft) in enumerate((
            (
                "clip-rejected-1",
                "sub-appeal-1",
                "Founder Q and A moment",
                "Flagged for low engagement",
                "Our clip reached 8400 organic views in Shorts feed with normal retention.",
            ),
            (
                "clip-rejected-2",
                "sub-appeal-2",
                "Audio gear comparison",
                "Flagged for missing disclosure",
                "The #ad disclosure appears in the caption and title from publish time.",
            ),
        ), start=1):
            make_clip(cid, c_joined.id, "posted", title, "youtube")
            cur = conn.execute(
                "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,verified_public,posted_at) "
                "VALUES(?,?,?,?,?,?,1,?)",
                (cid, a_yt_main, "youtube", f"idem-rej-{idx}", "published",
                 f"https://www.youtube.com/shorts/rejWire00{idx}", iso(now - timedelta(days=2))),
            )
            rej_post_id = cur.lastrowid
            sub = db.insert_submission(
                conn,
                post_id=rej_post_id,
                campaign_id=c_joined.id,
                status="rejected",
                marketplace_ref=f"cr-ref-rej-{idx}",
                submitted_at=iso(now - timedelta(days=2)),
                cr_status="rejected",
                cr_submission_id=f"cr-sub-rej-{idx}",
                submission_id=sid,
            )
            db.update_submission_sync(
                conn,
                sub.id,
                status="rejected",
                cr_status="rejected",
                cr_views=8400,
                rejection_note=note,
            )
            ev_dir = appeals_root / sid
            ev_dir.mkdir(parents=True, exist_ok=True)
            ev_png = ev_dir / "studio-overview.png"
            ev_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
            conn.execute(
                """INSERT INTO appeals(
                     submission_id, cr_submission_id, post_id, campaign_id, account_id,
                     platform, clip_title, rejection_note, category, rejected_at, deadline_at,
                     state, verdict, reasons_json, next_time, draft, evidence_dir,
                     pictures_json, files_json, organic_proven, created_at, updated_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    sid,
                    f"cr-sub-rej-{idx}",
                    rej_post_id,
                    c_joined.id,
                    a_yt_main,
                    "youtube",
                    title,
                    note,
                    "fake_views" if idx == 1 else "missing_disclosure",
                    iso(now - timedelta(hours=12)),
                    iso(now + timedelta(days=5)),
                    "ready",
                    "strong",
                    json.dumps(["Shorts feed traffic is 92% organic", "Watch time matches channel median"]),
                    "Keep captions clear and include #ad early.",
                    draft,
                    str(ev_dir),
                    json.dumps([{"kind": "picture", "path": str(ev_png), "name": ev_png.name}]),
                    json.dumps([{"kind": "picture", "path": str(ev_png), "name": ev_png.name}]),
                    1,
                    iso(now - timedelta(hours=11)),
                    iso(now - timedelta(hours=10)),
                ),
            )

        # 4. Add a cleanable spent file for janitor clean-preview / clean-run:
        #    a leftover old *.tmp crash marker inside sources/ (older than 6h).
        spent_dir = home / "sources"
        spent_dir.mkdir(parents=True, exist_ok=True)
        spent_file = spent_dir / "stale-download.part.tmp"
        spent_file.write_bytes(b"0" * 4096)
        old_ts = (now - timedelta(hours=12)).timestamp()
        os.utime(spent_file, (old_ts, old_ts))

        conn.commit()
    finally:
        conn.close()

    # 5. Prepare two local Studio/Editor mp4 files (one valid for queuing, one missing path for refusal).
    local_dir = home.parent / "studio-renders"
    local_dir.mkdir(parents=True, exist_ok=True)
    local_clip_a = _write_studio_mp4_with_proof(
        local_dir / "studio-render-a.mp4", "testsrc2=size=320x180:duration=2:rate=10"
    )
    local_clip_b = _write_studio_mp4_with_proof(
        local_dir / "studio-render-b.mp4", "smptebars=size=320x180:duration=2:rate=10"
    )
    missing_clip = local_dir / "gone-clip.mp4"

    return {
        "accounts": {
            "yt_main": a_yt_main,
            "ig_main": a_ig_main,
            "tt_signin": a_tt_signin,
            "ig_blocked": a_ig_blocked,
            "yt_paused": a_yt_paused,
        },
        "campaigns": {
            "joined": c_joined.id,
            "joined_key": appdata.campaign_key(c_joined.id),
            "open_clipster": c_open_clipster.id,
            "open_clipster_key": appdata.campaign_key(c_open_clipster.id),
            "open_vyro": c_open_vyro.id,
            "open_vyro_key": appdata.campaign_key(c_open_vyro.id),
            "paused": c_paused.id,
            "paused_key": appdata.campaign_key(c_paused.id),
            "closed": c_closed.id,
            "closed_key": appdata.campaign_key(c_closed.id),
        },
        "clips": {
            "ready_editable": "clip-ready-1",
            "ready_second": "clip-ready-2",
            "held": "clip-held-1",
            "failed": "clip-failed-1",
            "posted_paid": "clip-posted-paid",
            "posted_unknown": "clip-posted-unknown",
            "unpaid_posted": "clip-unpaid-posted",
            "unpaid_ready": "clip-unpaid-ready",
            "rejected_1": "clip-rejected-1",
            "rejected_2": "clip-rejected-2",
        },
        "appeals": {
            "waiting_1": "sub-appeal-1",
            "waiting_2": "sub-appeal-2",
            "evidence_png": str(home / "appeals" / "sub-appeal-1" / "studio-overview.png"),
        },
        "files": {
            "local_clip_a": str(local_clip_a),
            "local_clip_b": str(local_clip_b),
            "missing_clip": str(missing_clip),
            "spent_cleanable": str(spent_file),
        },
    }


if __name__ == "__main__":
    print(json.dumps(seed()))
