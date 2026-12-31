"""Contract tests for RV6 (Studio editor job backlink + janitor/wipe safety), RV7 (wipe sidecars/strangers/symlinks), and RV8 (appeal draft_revision)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from ab_editable_kit import (
    FakeDisk,
    NOW,
    age_tree,
    make_real_mp4,
    seed_home,
    seed_job_folder,
)
from autoclip import appbridge, cli, config, db, janitor
from unpaidkit import VISIBLE


def _bridge(capsys, *args: str) -> dict[str, Any]:
    capsys.readouterr()
    rc = cli.main(["app", *args])
    out = capsys.readouterr()
    assert rc == 0, (args, rc, out)
    lines = [ln for ln in out.out.splitlines() if ln.strip()]
    assert len(lines) == 1, f"Expected single JSON line for {args}: {out.out!r}"
    return json.loads(lines[0])


def _write_evidence(video_path: Path) -> Path:
    digest = hashlib.sha256(video_path.read_bytes()).hexdigest()
    ev_path = video_path.with_suffix(".evidence.json")
    ev_path.write_text(
        json.dumps({"clip_sha256": digest, "layers": VISIBLE}),
        encoding="utf-8",
    )
    return ev_path


# ---------------------------------------------------------------------------
# RV6: Queued Studio clip leads back to its editor job; janitor & wipe leave it untouched
# ---------------------------------------------------------------------------


@pytest.mark.allow_ffmpeg
def test_rv6_queued_studio_clip_job_present_and_gone_and_janitor_leaves_job_untouched(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    home = tmp_path / "autoclip_home"
    pk_home = tmp_path / "publikclip_home"
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(pk_home))

    cfg = seed_home(
        home,
        publikclip_home=pk_home,
        keep_editable=True,
        editable_max_gb=0.0001,
        job_retention_h=1.0,
        account_id="ig_ed",
        handle="creator_ed",
        platform="instagram",
        posting=True,
    )
    db.connect(cfg).close()

    # Create a user-owned Studio job folder (NOT in bot_jobs).
    src_video = make_real_mp4(tmp_path / "raw_source.mp4", duration_s=16, pattern="bars_a")
    job_id = "studio-job-42"
    job_dir = pk_home / "jobs" / job_id
    clip_mp4 = make_real_mp4(job_dir / "clips" / "clip_02.mp4", duration_s=16, pattern="bars_b")
    _write_evidence(clip_mp4)
    seed_job_folder(
        pk_home,
        job_id,
        source_path=src_video,
        clip_index=2,
        render_file=clip_mp4,
        edited=True,
        captions_burned=True,
    )

    q_res = _bridge(
        capsys,
        "clip-queue",
        "--file",
        str(clip_mp4),
        "--account",
        "ig_ed",
        "--title",
        "Studio knife trick",
    )
    assert q_res["ok"] is True, q_res
    cid = str(q_res["clip_id"])

    # clips.job_id stays empty and bot_jobs does NOT claim studio-job-42.
    conn = db.connect(cfg)
    try:
        row = conn.execute("SELECT job_id, clip_index FROM clips WHERE id=?", (cid,)).fetchone()
        assert row is not None
        assert not row[0], f"clips.job_id must stay empty for queued Studio clip, got {row!r}"
        assert job_id not in db.bot_job_ids(conn), "Queueing Studio output must not make the job bot-owned"

        cq_raw = db.kv_get(conn, f"clip_queue:{cid}")
        assert cq_raw is not None
        cq = json.loads(cq_raw)
        assert cq.get("editor_job") == job_id, cq
        assert cq.get("editor_clip") == 2, cq

        # 1. While Studio job is on disk: clip-job and status both lead back to studio-job-42 / clip 2.
        cj_present = _bridge(capsys, "clip-job", "--id", cid)
        assert cj_present["ok"] is True, cj_present
        assert cj_present.get("job_id") == job_id, cj_present
        assert cj_present.get("clip_index") == 2, cj_present

        st_present = appbridge.verb_status(cfg, procs=lambda: [])
        assert st_present["ok"] is True, st_present
        entry_present = next(
            (c for c in st_present["desk"]["stored_clips"] if str(c.get("clip_id")) == cid),
            None,
        )
        assert entry_present is not None, st_present["desk"]["stored_clips"]
        assert entry_present.get("job_id") == job_id, entry_present
        assert entry_present.get("clip_index") == 2, entry_present
        assert entry_present.get("editable") is True, entry_present

        # 2. Janitor sweep (even aged 100h and under tight cap / low disk) MUST NOT touch the Studio job.
        age_tree(job_dir, 100.0, NOW)
        fake_disk = FakeDisk(free_gb=1.0)
        monkeypatch.setattr(shutil, "disk_usage", fake_disk)
        janitor.sweep(conn, cfg, now=NOW)
        assert job_dir.exists() and clip_mp4.exists(), "Janitor must never delete a user Studio job"

        # 3. After the Studio job folder is gone from disk: clip-job refuses cleanly and status reflects non-editable.
        shutil.rmtree(job_dir)
        assert not job_dir.exists()

        cj_gone = _bridge(capsys, "clip-job", "--id", cid)
        assert cj_gone["ok"] is False, f"Expected clip-job to fail when Studio job folder is gone: {cj_gone}"

        st_gone = appbridge.verb_status(cfg, procs=lambda: [])
        assert st_gone["ok"] is True, st_gone
        entry_gone = next(
            (c for c in st_gone["desk"]["stored_clips"] if str(c.get("clip_id")) == cid),
            None,
        )
        assert entry_gone is not None, st_gone["desk"]["stored_clips"]
        assert entry_gone.get("editable") is False, entry_gone
    finally:
        conn.close()


@pytest.mark.allow_ffmpeg
def test_rv6_wipe_does_not_touch_queued_studio_editor_job(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    home = tmp_path / "autoclip_home_wipe"
    pk_home = tmp_path / "publikclip_home_wipe"
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(pk_home))

    cfg = seed_home(
        home,
        publikclip_home=pk_home,
        keep_editable=True,
        account_id="ig_ed",
        handle="creator_ed",
        platform="instagram",
        posting=True,
    )
    db.connect(cfg).close()

    src_video = make_real_mp4(tmp_path / "raw_source_w.mp4", duration_s=16, pattern="bars_a")
    job_id = "studio-job-keep-99"
    job_dir = pk_home / "jobs" / job_id
    clip_mp4 = make_real_mp4(job_dir / "clips" / "clip_01.mp4", duration_s=16, pattern="bars_b")
    _write_evidence(clip_mp4)
    seed_job_folder(
        pk_home,
        job_id,
        source_path=src_video,
        clip_index=1,
        render_file=clip_mp4,
        edited=True,
        captions_burned=True,
    )

    q_res = _bridge(
        capsys,
        "clip-queue",
        "--file",
        str(clip_mp4),
        "--account",
        "ig_ed",
        "--title",
        "Keep my studio job",
    )
    assert q_res["ok"] is True, q_res

    wipe_res = appbridge.verb_wipe(cfg, confirm="DELETE", procs=lambda: [])
    assert wipe_res["ok"] is True, wipe_res
    assert job_dir.exists(), "wipe must never delete a user Studio job referenced only by clip_queue"
    assert clip_mp4.exists(), "wipe must leave files inside user Studio job untouched"
    assert (job_dir / "render.json").exists()


# ---------------------------------------------------------------------------
# RV7: wipe removes clip sidecars & emptied folders, keeps strangers & folder symlinks
# ---------------------------------------------------------------------------


def test_rv7_wipe_removes_sidecars_and_emptied_folders_keeps_strangers_and_never_follows_folder_links(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "rv7_home"
    data_dir = tmp_path / "rv7_data"
    outside = tmp_path / "rv7_outside_precious"

    outside.mkdir(parents=True)
    outside_file = outside / "family_movie.mov"
    outside_file.write_bytes(b"PRECIOUS-OUTSIDE-CONTENT")

    home.mkdir(parents=True)
    (home / "profiles" / "ig1").mkdir(parents=True)
    doc = {
        "settings": {"llm": "gemini", "data_dir": str(data_dir)},
        "accounts": [
            {
                "id": "ig1",
                "platform": "instagram",
                "handle": "creator_rv7",
                "profile_dir": "profiles/ig1",
                "active": True,
                "posting": True,
            }
        ],
    }
    (home / "accounts.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))
    monkeypatch.setenv("AUTOCLIP_DATA", str(data_dir))

    cfg = config.load(home)
    conn = db.connect(cfg)
    try:
        # 1. Bot-recorded clip with .evidence.json and .cover.jpg sidecars in a subfolder that becomes empty.
        bot_clip_dir = data_dir / "clips" / "bot_only_sub"
        bot_clip_dir.mkdir(parents=True)
        bot_clip = bot_clip_dir / "bot_clip.mp4"
        bot_clip.write_bytes(b"bot-video-bytes")
        ev_sidecar = bot_clip.with_suffix(".evidence.json")
        ev_sidecar.write_text('{"layers": []}', encoding="utf-8")
        cover_sidecar = bot_clip.with_suffix(".cover.jpg")
        cover_sidecar.write_bytes(b"\xff\xd8\xffcover")

        conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("c-rv7-1", "camp-1", "sha-rv7-1", str(bot_clip), "{}", 80.0, "ready", "2026-12-01T00:00:00Z"),
        )

        # 2. Bot-recorded source in a subfolder that becomes empty.
        bot_src_dir = data_dir / "sources" / "bot_src_sub"
        bot_src_dir.mkdir(parents=True)
        bot_src = bot_src_dir / "episode.mp4"
        bot_src.write_bytes(b"bot-source-bytes")
        conn.execute(
            "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?, ?, ?, ?)",
            ("sha-rv7-1", "camp-1", str(bot_src), "2026-12-01T00:00:00Z"),
        )
        conn.commit()
    finally:
        conn.close()

    # 3. Stranger's files and folders under clips/ and sources/ (no clip/source row names them).
    stranger_clip_dir = data_dir / "clips" / "stranger_folder"
    stranger_clip_dir.mkdir(parents=True)
    stranger_clip = stranger_clip_dir / "wedding_edit.mp4"
    stranger_clip.write_bytes(b"STRANGER-CLIP")

    stranger_src_dir = data_dir / "sources" / "stranger_raw"
    stranger_src_dir.mkdir(parents=True)
    stranger_src = stranger_src_dir / "vacation.mov"
    stranger_src.write_bytes(b"STRANGER-SRC")

    # 4. Symlinks to an outside directory inside clips/ and sources/: MUST NEVER be followed.
    clips_link = data_dir / "clips" / "link_to_outside"
    sources_link = data_dir / "sources" / "link_to_outside"
    os.symlink(outside, clips_link)
    os.symlink(outside, sources_link)

    res = appbridge.verb_wipe(cfg, confirm="DELETE", procs=lambda: [])
    assert res["ok"] is True, res

    # Bot clip, both sidecars, and the now-empty bot_only_sub folder MUST be gone.
    assert not bot_clip.exists(), "Bot clip file must be removed"
    assert not ev_sidecar.exists(), "Bot clip .evidence.json sidecar must be removed"
    assert not cover_sidecar.exists(), "Bot clip .cover.jpg sidecar must be removed"
    assert not bot_clip_dir.exists(), "Emptied folder below clips/ must be removed"

    # Bot source and its emptied folder MUST be gone.
    assert not bot_src.exists(), "Bot source file must be removed"
    assert not bot_src_dir.exists(), "Emptied folder below sources/ must be removed"

    # Stranger's files AND their folders MUST stay and be listed in stayed[].
    assert stranger_clip.exists() and stranger_clip_dir.exists(), "Stranger clip and folder must stay"
    assert stranger_src.exists() and stranger_src_dir.exists(), "Stranger source and folder must stay"

    stayed_paths = [str(item.get("path", "")) for item in (res.get("stayed") or [])]
    assert any("wedding_edit.mp4" in p or "stranger_folder" in p for p in stayed_paths), (
        f"Stranger clip/folder missing from stayed: {res.get('stayed')}"
    )
    assert any("vacation.mov" in p or "stranger_raw" in p for p in stayed_paths), (
        f"Stranger source/folder missing from stayed: {res.get('stayed')}"
    )

    # Outside directory behind the folder symlinks MUST be completely untouched.
    assert outside.exists() and outside_file.exists(), "Folder symlink must never be followed by wipe"
    assert outside_file.read_bytes() == b"PRECIOUS-OUTSIDE-CONTENT"


# ---------------------------------------------------------------------------
# RV8: appeal-draft-set returns draft_revision; send with returned works, old is refused
# ---------------------------------------------------------------------------


def _seed_appeal_home(home: Path) -> Any:
    home.mkdir(parents=True, exist_ok=True)
    doc = {
        "settings": {
            "llm": "gemini",
            "appeals": {"enabled": True, "auto_send": False},
        },
        "accounts": [
            {
                "id": "yt-main",
                "platform": "youtube",
                "handle": "@creator_main",
                "active": True,
                "posting": True,
                "daily_cap": 3,
            }
        ],
    }
    (home / "accounts.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    cfg = config.load(home)
    conn = db.connect(cfg)
    try:
        now = datetime.now(timezone.utc)
        ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        rej = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        dl = (now + timedelta(days=28)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            "INSERT OR REPLACE INTO campaigns(id, source, url, json, score, status, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "camp-rv8",
                "content_rewards",
                "https://contentrewards.example/c/rv8",
                json.dumps({"id": "camp-rv8", "source": "content_rewards", "url": "https://contentrewards.example/c/rv8", "title": "Podcast Clip Rewards"}),
                4.0,
                "open",
                ts,
            ),
        )
        conn.execute(
            "INSERT OR REPLACE INTO posts(id, clip_id, account_id, platform, post_url, posted_at, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (501, "clip-501", "yt-main", "youtube", "https://youtube.com/shorts/rv8short", rej, "posted"),
        )
        conn.execute(
            """
            INSERT INTO appeals(
                submission_id, cr_submission_id, post_id, campaign_id, account_id, platform,
                clip_title, rejection_note, category, rejected_at, deadline_at, org_verified,
                state, verdict, reasons_json, next_time, draft, files_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "sub-rv8-1",
                "cr-rv8-1",
                501,
                "camp-rv8",
                "yt-main",
                "youtube",
                "Kitchen breakdown",
                "Views flagged",
                "views",
                rej,
                dl,
                0,
                "needs_review",
                "strong",
                json.dumps(["Organic Shorts feed traffic"]),
                "",
                "Initial draft before edit.",
                json.dumps([]),
                ts,
                ts,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return cfg


def test_rv8_appeal_draft_set_returns_revision_and_send_accepts_current_refuses_old(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    home = tmp_path / "rv8_home"
    cfg = _seed_appeal_home(home)
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))

    # Read initial revision via appeal-show.
    show0 = appbridge.verb_appeal_show(cfg, appeal_id="sub-rv8-1")
    assert show0["ok"] is True, show0
    rev0 = show0["appeal"]["draft_revision"]
    assert isinstance(rev0, int)

    # First save via CLI advances draft_revision and returns it directly in the JSON reply.
    save1 = _bridge(
        capsys,
        "appeal-draft-set",
        "--id",
        "sub-rv8-1",
        "--text",
        "First edited draft explaining organic Shorts views.",
    )
    assert save1["ok"] is True, save1
    assert "draft_revision" in save1, save1
    rev1 = save1["draft_revision"]
    assert isinstance(rev1, int) and rev1 > rev0, (rev0, rev1)

    # Second save advances draft_revision again.
    final_text = "Second edited draft with complete proof details."
    save2 = appbridge.verb_appeal_draft_set(
        cfg,
        appeal_id="sub-rv8-1",
        text=final_text,
    )
    assert save2["ok"] is True, save2
    rev2 = save2["draft_revision"]
    assert isinstance(rev2, int) and rev2 > rev1, (rev1, rev2)

    sent_calls: list[dict[str, Any]] = []

    def fake_sender(row, draft, files, before_final_click):
        before_final_click({"case_id": "case-rv8"})
        sent_calls.append({"draft": draft, "submission_id": row["submission_id"]})
        return {"ok": True, "case_id": "case-rv8"}

    # CLI appeal-send with old revision is also refused before touching any browser.
    cli_refused = _bridge(
        capsys,
        "appeal-send",
        "--id",
        "sub-rv8-1",
        "--draft-revision",
        str(rev1),
    )
    assert cli_refused["ok"] is False and cli_refused.get("code") == "draft_changed", cli_refused

    # Sending with OLD revision (rev0 or rev1) MUST be refused and NEVER call sender.
    for old_rev in (rev0, rev1):
        refused = appbridge.verb_appeal_send(
            cfg,
            appeal_id="sub-rv8-1",
            draft_revision=old_rev,
            sender=fake_sender,
        )
        assert refused["ok"] is False, (old_rev, refused)
        assert refused.get("code") == "draft_changed", refused
        assert refused.get("reason") == "draft_changed", refused
        assert refused.get("appeal", {}).get("draft_revision") == rev2, refused
        assert sent_calls == [], f"Old revision {old_rev} must not invoke sender"

    # Sending with the RETURNED revision (rev2) MUST succeed and send final_text.
    ok_send = appbridge.verb_appeal_send(
        cfg,
        appeal_id="sub-rv8-1",
        draft_revision=rev2,
        sender=fake_sender,
    )
    assert ok_send["ok"] is True, ok_send
    assert len(sent_calls) == 1
    assert sent_calls[0]["draft"] == final_text
