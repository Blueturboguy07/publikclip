"""CLI tests for App Hooks AH11 (clean-preview / clean-run) and AH12 (wipe).

Written strictly from docs/INVARIANTS.md (AH11, AH12, J1 to J5, AB13, AB20),
ux-contract.md, and CONTRACT-NOTES.md.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import signal
import warnings
from datetime import timedelta
from pathlib import Path

import ab_editable_kit as edkit
import abkit
import apphookkit as kit
from autoclip import config, db


# ---------------------------------------------------------------------------
# AH11: clean-preview and clean-run
# ---------------------------------------------------------------------------


def _try_symlink(target: Path, link_path: Path) -> bool:
    """Create a symlink when OS privileges allow; on unprivileged Windows skip only the symlink part."""
    try:
        os.symlink(target, link_path, target_is_directory=target.is_dir())
        return True
    except (OSError, NotImplementedError) as exc:
        warnings.warn(
            f"Skipping symlink part only ({link_path.name}): symlink creation unavailable on this OS/privilege level ({exc})",
            RuntimeWarning,
            stacklevel=2,
        )
        return False


def _is_relative_display_path(raw: str) -> bool:
    norm = raw.replace("\\", "/")
    if not norm or norm.startswith("/"):
        return False
    if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
        return False
    return not Path(raw).is_absolute()


def _seed_janitor_home(tmp_path: Path) -> dict[str, Path]:
    home = tmp_path / "home"
    outside = tmp_path / "outside_target"
    outside.mkdir(parents=True, exist_ok=True)
    outside_file = outside / "precious.mp4"
    outside_file.write_bytes(b"DO-NOT-DELETE-OUTSIDE" * 200)

    _cfg, conn = kit.seed_real_home(home)
    try:
        camp = kit.seed_campaign(
            conn,
            cid="cr-live",
            source="contentrewards",
            title="Live Clean Test",
            status="joined",
        )
        # Ensure ends_at is comfortably in the future per J3.
        camp.ends_at = (kit.now_utc() + timedelta(days=30)).isoformat()
        conn.execute("UPDATE campaigns SET json=? WHERE id=?", (camp.to_json(), camp.id))

        # Queued ready clip -> clip stays; its plain cut source has no kept editable clip so it goes.
        ready_clip = kit.seed_clip(
            conn,
            home,
            clip_id="clip-queued-ready",
            campaign_id="cr-live",
            platform="instagram",
            status="ready",
            clip_size_bytes=2048,
            src_size_bytes=1536,
        )
        ready_src = home / "sources" / "cr-live_clip-queued-ready.mp4"

        # Spent failed clip + unheld excluded clip -> clips and their plain cut sources go.
        failed_clip = kit.seed_clip(
            conn,
            home,
            clip_id="clip-spent-failed",
            campaign_id="cr-live",
            platform="instagram",
            status="failed",
            clip_size_bytes=4096,
            src_size_bytes=1024,
        )
        excl_clip = kit.seed_clip(
            conn,
            home,
            clip_id="clip-spent-excl",
            campaign_id="cr-live",
            platform="instagram",
            status="excluded",
            clip_size_bytes=6144,
            src_size_bytes=1024,
        )
        conn.commit()
    finally:
        conn.close()

    # Export file and unrelated user file -> MUST stay.
    export_file = home / "exports" / "final_export.mp4"
    export_file.parent.mkdir(parents=True, exist_ok=True)
    export_file.write_bytes(b"EXPORT-KEEP" * 100)

    user_file = home / "owner_notes.txt"
    user_file.write_text("Personal notes not made by the app\n", encoding="utf-8")

    # Symlink inside clips pointing outside home -> must never delete outside target.
    escape_link = home / "clips" / "outside_link.mp4"
    _try_symlink(outside_file, escape_link)

    return {
        "home": home,
        "outside_file": outside_file,
        "ready_clip": ready_clip,
        "ready_src": ready_src,
        "failed_clip": failed_clip,
        "excl_clip": excl_clip,
        "export_file": export_file,
        "user_file": user_file,
        "escape_link": escape_link,
    }


def _seed_uncut_source(conn, home: Path, *, campaign_id: str, name: str, size_bytes: int) -> Path:
    src = home / "sources" / name
    kit.make_dummy_mp4(src, size_bytes=size_bytes)
    sha = hashlib.sha256(f"uncut-{name}".encode("utf-8")).hexdigest()[:32]
    conn.execute(
        "INSERT OR REPLACE INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
        (sha, campaign_id, str(src), kit.now_utc().isoformat()),
    )
    return src


def test_ah11_clean_preview_matches_clean_run_and_protects_user_and_live_files(tmp_path: Path):
    paths = _seed_janitor_home(tmp_path)
    home = paths["home"]

    # clean-preview is strictly read-only.
    before = kit.snapshot_tree(home)
    prev = kit.run_hook(home, ["clean-preview"])
    kit.assert_tree_unchanged(before, kit.snapshot_tree(home), "clean-preview read-only")

    assert prev["ok"] is True
    assert prev["dry_run"] is True
    assert isinstance(prev["file_count"], int) and prev["file_count"] >= 2
    assert isinstance(prev["freed_bytes"], int) and prev["freed_bytes"] >= 10240
    assert prev["errors"] == []

    # clean-run removes EXACTLY what clean-preview reported.
    run1 = kit.run_hook(home, ["clean-run"])
    assert run1["ok"] is True
    assert run1["dry_run"] is False
    assert run1["file_count"] == prev["file_count"]
    assert run1["freed_bytes"] == prev["freed_bytes"]
    assert run1["errors"] == []

    # Spent clips and spent plain cut footage are gone; queued clips, exports, user files, and outside target stay.
    assert not paths["failed_clip"].exists()
    assert not paths["excl_clip"].exists()
    assert not paths["ready_src"].exists()
    assert paths["ready_clip"].exists()
    assert paths["export_file"].exists()
    assert paths["user_file"].exists()
    assert paths["outside_file"].exists()
    assert paths["outside_file"].read_bytes() == b"DO-NOT-DELETE-OUTSIDE" * 200

    # Repeat clean-run is idempotent and reports 0 files.
    run2 = kit.run_hook(home, ["clean-run"])
    assert run2["ok"] is True
    assert run2["dry_run"] is False
    assert run2["file_count"] == 0
    assert run2["freed_bytes"] == 0


def test_ah11_clean_source_footage_cut_uncut_and_needed_by_editable_clip(tmp_path: Path):
    """AH11 updated rule:
    - Downloaded campaign footage already cut into clips is spent and goes,
      unless a kept editable clip still needs it.
    - Footage not yet cut, queued and held clips, exports, and files outside bot work folders stay.
    - clean-preview lists the exact same total that clean-run frees.
    """
    home = tmp_path / "ah11_sources_home"
    pub_home = tmp_path / "ah11_pk_home"
    pub_home.mkdir(parents=True, exist_ok=True)
    (pub_home / "autoclip-home.txt").write_text(str(home.resolve()) + "\n", encoding="utf-8")

    _cfg, conn = kit.seed_real_home(
        home,
        publikclip_home=str(pub_home),
        keep_editable=True,
    )
    try:
        camp = kit.seed_campaign(conn, cid="cr-src-rule", source="contentrewards", status="joined")
        camp.ends_at = (kit.now_utc() + timedelta(days=30)).isoformat()
        conn.execute("UPDATE campaigns SET json=? WHERE id=?", (camp.to_json(), camp.id))

        # 1. Cut footage with NO kept editable clip -> MUST GO; its queued clip STAYS.
        plain_src = home / "sources" / "cut_plain.mp4"
        plain_clip = kit.seed_clip(
            conn,
            home,
            clip_id="clip-plain-ready",
            campaign_id="cr-src-rule",
            status="ready",
            src_path=plain_src,
            src_size_bytes=5120,
            clip_size_bytes=2048,
        )

        # 2. Footage not yet cut (no clip row references it) -> MUST STAY.
        uncut_src = _seed_uncut_source(conn, home, campaign_id="cr-src-rule", name="not_yet_cut.mp4", size_bytes=7168)

        # 3. Cut footage needed by a kept editable ready clip -> BOTH source and job folder MUST STAY.
        ed_ready_src = home / "sources" / "cut_editable_ready.mp4"
        ed_ready_clip = kit.seed_clip(
            conn,
            home,
            clip_id="clip-ed-ready",
            campaign_id="cr-src-rule",
            status="ready",
            src_path=ed_ready_src,
            src_size_bytes=8192,
            clip_size_bytes=2048,
            job_id="job-ed-ready",
            clip_index=1,
        )
        db.record_bot_job(conn, "job-ed-ready")
        ed_ready_job_dir = edkit.seed_job_folder(
            pub_home,
            "job-ed-ready",
            source_path=ed_ready_src,
            clip_index=1,
            render_file=ed_ready_clip,
            now=kit.now_utc(),
        )

        # 4. Cut footage needed by a kept editable HELD clip -> clip, source, and job folder MUST STAY.
        ed_held_src = home / "sources" / "cut_editable_held.mp4"
        ed_held_clip = kit.seed_clip(
            conn,
            home,
            clip_id="clip-ed-held",
            campaign_id="cr-src-rule",
            status="excluded",
            src_path=ed_held_src,
            src_size_bytes=6144,
            clip_size_bytes=2048,
            job_id="job-ed-held",
            clip_index=1,
        )
        db.kv_set(conn, "clip_hold:clip-ed-held", json.dumps({"ts": kit.now_utc().isoformat(), "reason": "review"}))
        db.record_bot_job(conn, "job-ed-held")
        ed_held_job_dir = edkit.seed_job_folder(
            pub_home,
            "job-ed-held",
            source_path=ed_held_src,
            clip_index=1,
            render_file=ed_held_clip,
            now=kit.now_utc(),
        )

        # 5. Plain held clip (no job_id) -> held clip stays, its plain cut source goes.
        plain_held_src = home / "sources" / "cut_plain_held.mp4"
        plain_held_clip = kit.seed_clip(
            conn,
            home,
            clip_id="clip-plain-held",
            campaign_id="cr-src-rule",
            status="excluded",
            src_path=plain_held_src,
            src_size_bytes=4096,
            clip_size_bytes=2048,
        )
        db.kv_set(conn, "clip_hold:clip-plain-held", json.dumps({"ts": kit.now_utc().isoformat(), "reason": "review"}))

        conn.commit()
    finally:
        conn.close()

    # 6. Export and file outside bot work folders -> MUST STAY.
    export_file = home / "exports" / "master_export.mp4"
    export_file.parent.mkdir(parents=True, exist_ok=True)
    export_file.write_bytes(b"X" * 3000)

    user_outside_work = home / "my_receipts" / "invoice.txt"
    user_outside_work.parent.mkdir(parents=True, exist_ok=True)
    user_outside_work.write_text("keep outside bot work folders\n", encoding="utf-8")

    # Preview must be strictly read-only and match the exact expected spent footage bytes (5120 + 4096 = 9216).
    before_home = kit.snapshot_tree(home)
    before_pk = kit.snapshot_tree(pub_home)
    prev = kit.run_hook(home, ["clean-preview"], publikclip_home=pub_home)
    kit.assert_tree_unchanged(before_home, kit.snapshot_tree(home), "clean-preview home read-only")
    kit.assert_tree_unchanged(before_pk, kit.snapshot_tree(pub_home), "clean-preview pk read-only")

    assert prev["ok"] is True and prev["dry_run"] is True
    assert prev["file_count"] == 2
    assert prev["freed_bytes"] == 5120 + 4096

    # clean-run must free the exact same file_count and freed_bytes as clean-preview.
    run1 = kit.run_hook(home, ["clean-run"], publikclip_home=pub_home)
    assert run1["ok"] is True and run1["dry_run"] is False
    assert run1["file_count"] == prev["file_count"]
    assert run1["freed_bytes"] == prev["freed_bytes"]

    # Verify every keep/delete expectation.
    assert not plain_src.exists(), "cut footage without editable clip must go"
    assert not plain_held_src.exists(), "cut footage of non-editable held clip must go"
    assert uncut_src.exists(), "footage not yet cut must stay"
    assert ed_ready_src.exists(), "cut footage needed by kept editable ready clip must stay"
    assert ed_ready_job_dir.exists()
    assert ed_held_src.exists(), "cut footage needed by kept editable held clip must stay"
    assert ed_held_job_dir.exists()
    assert plain_clip.exists(), "queued ready clip must stay"
    assert ed_ready_clip.exists(), "queued editable ready clip must stay"
    assert ed_held_clip.exists(), "held editable clip must stay"
    assert plain_held_clip.exists(), "held plain clip must stay"
    assert export_file.exists(), "exports must stay"
    assert user_outside_work.exists(), "files outside bot work folders must stay"


def test_ah11_clean_generated_mixed_files_against_rule_model(tmp_path: Path):
    """Fixed-seed generated account with many files in mixed states verified against
    an independent AH11 rule model for both clean-preview and clean-run.
    """
    rng = random.Random(20261229)
    home = tmp_path / "ah11_model_home"
    pub_home = tmp_path / "ah11_model_pk"
    outside = tmp_path / "ah11_model_outside"
    pub_home.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)
    (pub_home / "autoclip-home.txt").write_text(str(home.resolve()) + "\n", encoding="utf-8")

    _cfg, conn = kit.seed_real_home(
        home,
        publikclip_home=str(pub_home),
        keep_editable=True,
    )

    # Model tracks (path, expected_keep, size_bytes, label).
    tracked: list[tuple[Path, bool, int, str]] = []
    # Guarantee every category appears at least twice, then add 10 random items.
    categories = [
        "uncut_source",
        "uncut_source",
        "plain_ready",
        "plain_ready",
        "editable_ready",
        "editable_ready",
        "editable_held",
        "editable_held",
        "plain_held",
        "plain_held",
        "spent_failed",
        "spent_failed",
        "spent_excluded",
        "spent_excluded",
        "export_file",
        "export_file",
        "user_file",
        "user_file",
    ]
    pool = [
        "uncut_source",
        "plain_ready",
        "editable_ready",
        "editable_held",
        "plain_held",
        "spent_failed",
        "spent_excluded",
        "export_file",
        "user_file",
    ]
    categories.extend(rng.choice(pool) for _ in range(10))
    rng.shuffle(categories)

    try:
        camp = kit.seed_campaign(conn, cid="cr-mix", source="contentrewards", status="joined")
        camp.ends_at = (kit.now_utc() + timedelta(days=30)).isoformat()
        conn.execute("UPDATE campaigns SET json=? WHERE id=?", (camp.to_json(), camp.id))

        for i, cat in enumerate(categories):
            src_sz = rng.randint(1200, 9000)
            clip_sz = rng.randint(1500, 8000)

            if cat == "uncut_source":
                src = _seed_uncut_source(conn, home, campaign_id="cr-mix", name=f"uncut_{i}.mp4", size_bytes=src_sz)
                tracked.append((src, True, src_sz, f"uncut_source_{i}"))

            elif cat == "plain_ready":
                src = home / "sources" / f"plain_ready_src_{i}.mp4"
                clip = kit.seed_clip(
                    conn, home, clip_id=f"c-pr-{i}", campaign_id="cr-mix", status="ready",
                    src_path=src, src_size_bytes=src_sz, clip_size_bytes=clip_sz,
                )
                tracked.append((clip, True, clip_sz, f"plain_ready_clip_{i}"))
                tracked.append((src, False, src_sz, f"plain_ready_src_{i}"))

            elif cat == "editable_ready":
                jid = f"job-er-{i}"
                src = home / "sources" / f"ed_ready_src_{i}.mp4"
                clip = kit.seed_clip(
                    conn, home, clip_id=f"c-er-{i}", campaign_id="cr-mix", status="ready",
                    src_path=src, src_size_bytes=src_sz, clip_size_bytes=clip_sz,
                    job_id=jid, clip_index=1,
                )
                db.record_bot_job(conn, jid)
                edkit.seed_job_folder(pub_home, jid, source_path=src, clip_index=1, render_file=clip, now=kit.now_utc())
                tracked.append((clip, True, clip_sz, f"editable_ready_clip_{i}"))
                tracked.append((src, True, src_sz, f"editable_ready_src_{i}"))

            elif cat == "editable_held":
                jid = f"job-eh-{i}"
                src = home / "sources" / f"ed_held_src_{i}.mp4"
                clip = kit.seed_clip(
                    conn, home, clip_id=f"c-eh-{i}", campaign_id="cr-mix", status="excluded",
                    src_path=src, src_size_bytes=src_sz, clip_size_bytes=clip_sz,
                    job_id=jid, clip_index=1,
                )
                db.kv_set(conn, f"clip_hold:c-eh-{i}", json.dumps({"ts": kit.now_utc().isoformat()}))
                db.record_bot_job(conn, jid)
                edkit.seed_job_folder(pub_home, jid, source_path=src, clip_index=1, render_file=clip, now=kit.now_utc())
                tracked.append((clip, True, clip_sz, f"editable_held_clip_{i}"))
                tracked.append((src, True, src_sz, f"editable_held_src_{i}"))

            elif cat == "plain_held":
                src = home / "sources" / f"plain_held_src_{i}.mp4"
                clip = kit.seed_clip(
                    conn, home, clip_id=f"c-ph-{i}", campaign_id="cr-mix", status="excluded",
                    src_path=src, src_size_bytes=src_sz, clip_size_bytes=clip_sz,
                )
                db.kv_set(conn, f"clip_hold:c-ph-{i}", json.dumps({"ts": kit.now_utc().isoformat()}))
                tracked.append((clip, True, clip_sz, f"plain_held_clip_{i}"))
                tracked.append((src, False, src_sz, f"plain_held_src_{i}"))

            elif cat == "spent_failed":
                src = home / "sources" / f"spent_fail_src_{i}.mp4"
                clip = kit.seed_clip(
                    conn, home, clip_id=f"c-sf-{i}", campaign_id="cr-mix", status="failed",
                    src_path=src, src_size_bytes=src_sz, clip_size_bytes=clip_sz,
                )
                tracked.append((clip, False, clip_sz, f"spent_failed_clip_{i}"))
                tracked.append((src, False, src_sz, f"spent_failed_src_{i}"))

            elif cat == "spent_excluded":
                src = home / "sources" / f"spent_excl_src_{i}.mp4"
                clip = kit.seed_clip(
                    conn, home, clip_id=f"c-se-{i}", campaign_id="cr-mix", status="excluded",
                    src_path=src, src_size_bytes=src_sz, clip_size_bytes=clip_sz,
                )
                tracked.append((clip, False, clip_sz, f"spent_excluded_clip_{i}"))
                tracked.append((src, False, src_sz, f"spent_excluded_src_{i}"))

            elif cat == "export_file":
                exp = home / "exports" / f"export_{i}.mp4"
                exp.parent.mkdir(parents=True, exist_ok=True)
                exp.write_bytes(b"E" * clip_sz)
                tracked.append((exp, True, clip_sz, f"export_{i}"))

            elif cat == "user_file":
                uf = home / f"owner_folder_{i % 3}" / f"note_{i}.txt"
                uf.parent.mkdir(parents=True, exist_ok=True)
                uf.write_bytes(b"U" * src_sz)
                tracked.append((uf, True, src_sz, f"user_file_{i}"))

        conn.commit()
    finally:
        conn.close()

    # Add an outside file linked from clips/ to verify symlinks are never followed.
    outside_target = outside / "linked_keep.mp4"
    outside_target.write_bytes(b"K" * 4096)
    _try_symlink(outside_target, home / "clips" / "symlink_outside.mp4")

    expected_deleted = [(p, sz, lbl) for (p, keep, sz, lbl) in tracked if not keep]
    expected_count = len(expected_deleted)
    expected_bytes = sum(sz for (_p, sz, _lbl) in expected_deleted)
    assert expected_count >= 8

    # clean-preview must be read-only and match the independent model exactly.
    before_home = kit.snapshot_tree(home)
    before_pk = kit.snapshot_tree(pub_home)
    prev = kit.run_hook(home, ["clean-preview"], publikclip_home=pub_home)
    kit.assert_tree_unchanged(before_home, kit.snapshot_tree(home), "model clean-preview home")
    kit.assert_tree_unchanged(before_pk, kit.snapshot_tree(pub_home), "model clean-preview pk")

    assert prev["ok"] is True and prev["dry_run"] is True
    assert prev["file_count"] == expected_count, f"preview count {prev['file_count']} != model {expected_count}"
    assert prev["freed_bytes"] == expected_bytes, f"preview bytes {prev['freed_bytes']} != model {expected_bytes}"

    # clean-run must match clean-preview (and the model) and leave every tracked file in its exact model state.
    run1 = kit.run_hook(home, ["clean-run"], publikclip_home=pub_home)
    assert run1["ok"] is True and run1["dry_run"] is False
    assert run1["file_count"] == prev["file_count"]
    assert run1["freed_bytes"] == prev["freed_bytes"]

    for path, keep, _sz, label in tracked:
        assert path.exists() is keep, f"Model mismatch for {label} ({path.name}): expected exists={keep}"
    assert outside_target.exists() and outside_target.read_bytes() == b"K" * 4096

    # Repeat clean-run frees nothing more.
    run2 = kit.run_hook(home, ["clean-run"], publikclip_home=pub_home)
    assert run2["ok"] is True and run2["file_count"] == 0 and run2["freed_bytes"] == 0


def test_ah11_clean_empty_home_loop_lock_db_locked_and_bad_args(tmp_path: Path):
    empty_home = tmp_path / "empty-clean-home"
    r_prev = kit.run_hook(empty_home, ["clean-preview"])
    assert r_prev["ok"] is True
    assert r_prev["dry_run"] is True
    assert r_prev["file_count"] == 0
    assert not empty_home.exists(), "clean-preview must never create AUTOCLIP_HOME or state.db"

    r_run = kit.run_hook(empty_home, ["clean-run"])
    assert r_run["ok"] is True
    assert r_run["file_count"] == 0

    home = tmp_path / "lock-home"
    _cfg, conn = kit.seed_real_home(home)
    conn.close()

    with abkit.hold_loop_lock(home / "loop.lock"):
        assert kit.run_hook(home, ["clean-preview"])["ok"] is True
        assert kit.run_hook(home, ["clean-run"])["ok"] is True

    with kit.hold_db_write_lock(home / "state.db"):
        assert kit.run_hook(home, ["clean-preview"])["code"] == "db_locked"
        assert kit.run_hook(home, ["clean-run"])["code"] == "db_locked"

    assert kit.run_hook(home, ["clean-preview", "--bad"])["code"] == "bad_args"
    assert kit.run_hook(home, ["clean-run", "--bad"])["code"] == "bad_args"


# ---------------------------------------------------------------------------
# AH12: wipe
# ---------------------------------------------------------------------------


def test_ah12_wipe_wrong_confirm_does_nothing_and_leaves_bot_running(tmp_path: Path):
    home = tmp_path / "home"
    pub_home = tmp_path / "publikclip_home"
    pub_home.mkdir(parents=True, exist_ok=True)
    (pub_home / "secrets.json").write_text('{"key": "val"}\n', encoding="utf-8")
    (pub_home / "jobs").mkdir(parents=True, exist_ok=True)
    (pub_home / "jobs" / "job1.json").write_text('{"id": 1}\n', encoding="utf-8")

    _cfg, conn = kit.seed_real_home(home)
    conn.close()

    with kit.spawn_fake_owned_loop(home) as loop_proc:
        snap_home = kit.snapshot_tree(home)
        snap_pub = kit.snapshot_tree(pub_home)

        for bad_args in (
            ["wipe"],
            ["wipe", "--confirm", "delete"],
            ["wipe", "--confirm", "Delete"],
            ["wipe", "--confirm", "YES"],
            ["wipe", "--confirm", "DELETE "],
            ["wipe", "--confirm", ""],
        ):
            r = kit.run_hook(home, bad_args, publikclip_home=pub_home)
            assert r["ok"] is False
            assert r["code"] == "confirm_required", f"{bad_args} -> {r}"
            assert loop_proc.poll() is None, f"{bad_args} must NOT stop the running bot"
            kit.assert_tree_unchanged(snap_home, kit.snapshot_tree(home), f"wipe refused home {bad_args}")
            kit.assert_tree_unchanged(snap_pub, kit.snapshot_tree(pub_home), f"wipe refused pub {bad_args}")


def _find_stayed(stayed: list[dict], expected_path: str) -> dict:
    want = expected_path.replace("\\", "/")
    matches = [
        item
        for item in stayed
        if isinstance(item, dict) and str(item.get("path", "")).replace("\\", "/") == want
    ]
    assert matches, f"Expected {want!r} in stayed={stayed}"
    return matches[0]


def test_ah12_wipe_exact_delete_stops_bot_and_adlabel_removes_only_app_data_and_never_follows_symlinks(tmp_path: Path):
    home = tmp_path / "My Bot Café"
    data_dir = tmp_path / "Data Dir José"
    pub_home = tmp_path / "PublikClip App"
    outside = tmp_path / "outside_precious"

    outside.mkdir(parents=True, exist_ok=True)
    outside_file = outside / "do_not_touch.txt"
    outside_file.write_text("SAFE-OUTSIDE-FILE\n", encoding="utf-8")
    outside_dir = outside / "safe_folder"
    outside_dir.mkdir()
    outside_dir_file = outside_dir / "inside.txt"
    outside_dir_file.write_text("SAFE-OUTSIDE-DIR\n", encoding="utf-8")

    # Populate bot-recorded media + sidecars + owned work folders alongside unrecorded media/work (AB24, RV7).
    bot_src_dir = data_dir / "sources" / "bot_src_sub"
    bot_src_dir.mkdir(parents=True, exist_ok=True)
    bot_src = bot_src_dir / "recorded_src.mp4"
    bot_src.write_bytes(b"BOT-RECORDED-SOURCE")

    bot_clip_dir = data_dir / "clips" / "bot_clip_sub"
    bot_clip_dir.mkdir(parents=True, exist_ok=True)
    bot_clip = bot_clip_dir / "recorded_clip.mp4"
    bot_clip.write_bytes(b"BOT-RECORDED-CLIP")
    bot_clip_ev = bot_clip.with_suffix(".evidence.json")
    bot_clip_ev.write_text('{"layers": []}', encoding="utf-8")
    bot_clip_cover = bot_clip.with_suffix(".cover.jpg")
    bot_clip_cover.write_bytes(b"\xff\xd8\xffcover")

    unrecorded_src = data_dir / "sources" / "unrecorded_src.mp4"
    unrecorded_src.write_bytes(b"UNRECORDED-SOURCE")
    unrecorded_clip = data_dir / "clips" / "unrecorded_clip.mp4"
    unrecorded_clip.write_bytes(b"UNRECORDED-CLIP")

    owned_clip_job = data_dir / "clip_jobs" / "bot_owned_job"
    owned_clip_job.mkdir(parents=True, exist_ok=True)
    (owned_clip_job / "work.bin").write_bytes(b"BOT-WORK")

    unmarked_clip_job = data_dir / "clip_jobs" / "unmarked_job"
    unmarked_clip_job.mkdir(parents=True, exist_ok=True)
    unmarked_clip_job_file = unmarked_clip_job / "item.bin"
    unmarked_clip_job_file.write_bytes(b"UNMARKED-WORK")

    unrelated_in_data = data_dir / "my_personal_video.mov"
    unrelated_in_data.write_bytes(b"PERSONAL")

    _cfg, conn = kit.seed_real_home(home, data_dir=str(data_dir))
    (owned_clip_job / config.BOT_WORK_MARKER).write_text(str(home.resolve()), encoding="utf-8")
    try:
        conn.execute(
            "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?, ?, ?, ?)",
            ("sha-wipe-src-1", "cr-wipe", str(bot_src), "2026-12-01T00:00:00Z"),
        )
        conn.execute(
            "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("clip-wipe-1", "cr-wipe", "sha-wipe-src-1", str(bot_clip), "{}", 85.0, "ready", "2026-12-01T00:00:00Z"),
        )
        db.record_bot_job(conn, "bot-studio-job")
        conn.commit()
    finally:
        conn.close()

    # Populate known app folders inside AUTOCLIP_HOME (including AH12 signin_sessions).
    (home / "profiles" / "ig1").mkdir(parents=True, exist_ok=True)
    (home / "profiles" / "ig1" / "Cookies").write_text("cookie-data", encoding="utf-8")
    (home / "logs").mkdir(parents=True, exist_ok=True)
    (home / "logs" / "loop.log").write_text("log line\n", encoding="utf-8")
    (home / "evidence" / "ev1").mkdir(parents=True, exist_ok=True)
    (home / "evidence" / "ev1" / "shot.png").write_bytes(b"PNG")
    (home / "appeals" / "a1").mkdir(parents=True, exist_ok=True)
    (home / "appeals" / "a1" / "letter.pdf").write_bytes(b"PDF")
    (home / "signin_sessions").mkdir(parents=True, exist_ok=True)
    (home / "signin_sessions" / "sess-ig1.json").write_text('{"state": "done"}', encoding="utf-8")
    (home / "PAUSE").write_text("paused\n", encoding="utf-8")

    # Unrelated user-created files inside AUTOCLIP_HOME must stay and be listed in stayed[].
    user_note = home / "personal_notes.txt"
    user_note.write_text("Keep my notes\n", encoding="utf-8")
    user_dir = home / "tax_2026"
    user_dir.mkdir()
    user_receipt = user_dir / "receipt.txt"
    user_receipt.write_text("Keep my receipt\n", encoding="utf-8")

    # Symlinks inside AUTOCLIP_HOME and data_dir pointing OUTSIDE must NEVER delete outside targets.
    _try_symlink(outside_file, home / "logs" / "link_to_outside_file.txt")
    _try_symlink(outside_dir, home / "profiles" / "link_to_outside_dir")
    _try_symlink(outside_file, data_dir / "clips" / "link_to_outside_clip.mp4")
    _try_symlink(outside_dir, data_dir / "sources" / "link_to_outside_src")

    # Populate PUBLIKCLIP_HOME with removable app data, AH12 llm-cache, bot + Studio jobs,
    # protected app folders (models, bin, env, env-autoclip), Studio db.sqlite3, and unrelated file.
    pub_home.mkdir(parents=True, exist_ok=True)
    bot_pub_job = pub_home / "jobs" / "bot-studio-job"
    bot_pub_job.mkdir(parents=True, exist_ok=True)
    (bot_pub_job / "job.json").write_text("{}", encoding="utf-8")
    unrecorded_pub_job = pub_home / "jobs" / "personal-studio-job"
    unrecorded_pub_job.mkdir(parents=True, exist_ok=True)
    unrecorded_pub_job_file = unrecorded_pub_job / "j1.json"
    unrecorded_pub_job_file.write_text("{\"owner\": \"studio\"}", encoding="utf-8")
    (pub_home / "llm-cache").mkdir(parents=True, exist_ok=True)
    (pub_home / "llm-cache" / "cached.json").write_text('{"ok": true}', encoding="utf-8")
    for fn in ("secrets.json", "publik.json", "publik-status.json", "instagram.json", "app-settings.json", "onboarded"):
        (pub_home / fn).write_text("app-data", encoding="utf-8")
    for protected_dir in ("models", "env", "env-autoclip", "bin"):
        (pub_home / protected_dir).mkdir()
        (pub_home / protected_dir / "keep.txt").write_text("bundled-runtime", encoding="utf-8")
    studio_db = pub_home / "db.sqlite3"
    studio_db.write_bytes(b"SQLite format 3\x00studio-sessions")
    pub_user_file = pub_home / "owner_readme.txt"
    pub_user_file.write_text("keep me too", encoding="utf-8")

    # Start both an owned bot loop AND a live detached adlabel-fix job, then wipe --confirm DELETE.
    adlabel_started = tmp_path / "wipe_adlabel.pid"
    adlabel_pid: int | None = None
    try:
        (home / "PAUSE").unlink()
        r_fix = kit.run_hook(
            home,
            ["adlabel-fix", "--limit", "1"],
            fake_adlabel=True,
            adlabel_delay_s=20.0,
            adlabel_started=adlabel_started,
        )
        assert r_fix["ok"] is True and r_fix.get("started") is True
        adlabel_pid = int(r_fix["pid"])
        kit.wait_for_file(adlabel_started, timeout_s=60.0)
        (home / "PAUSE").write_text("paused\n", encoding="utf-8")

        with kit.spawn_fake_owned_loop(home) as loop_proc:
            res = kit.run_hook(home, ["wipe", "--confirm", "DELETE"], publikclip_home=pub_home)
            assert res["ok"] is True
            assert kit.wait_for_pid_exit(loop_proc.pid, timeout_s=30.0, proc=loop_proc), "wipe must stop owned bot process"
            assert kit.wait_for_pid_exit(adlabel_pid, timeout_s=30.0), "wipe must stop running adlabel-fix process"
    finally:
        if adlabel_pid is not None:
            try:
                sig = signal.SIGTERM if os.name == "nt" else signal.SIGKILL
                abkit.REAL_OS_KILL(adlabel_pid, sig)
            except (OSError, SystemError):
                pass

    # AH12 paths ruling: relative or shortened paths are fine, a full private path is not.
    kit.assert_no_secrets_or_private_paths(
        res,
        home=home,
        extra_private_roots=(data_dir, pub_home, outside),
        label="wipe --confirm DELETE",
    )

    # Known bot home data (including AH12 signin_sessions) is removed.
    for gone in (
        home / "state.db",
        home / "accounts.yaml",
        home / "profiles",
        home / "logs",
        home / "evidence",
        home / "appeals",
        home / "signin_sessions",
        home / "PAUSE",
    ):
        assert not gone.exists(), f"Expected wipe to remove {gone}"

    # AB24 + RV7: bot-recorded media, its sidecars, emptied subfolders below sources/clips,
    # owned clip_jobs subfolder, and bot-recorded Studio job folder are removed.
    for gone_media in (
        bot_src,
        bot_src_dir,
        bot_clip,
        bot_clip_ev,
        bot_clip_cover,
        bot_clip_dir,
        owned_clip_job,
        bot_pub_job,
    ):
        assert not gone_media.exists(), f"Expected wipe to remove recorded/owned {gone_media}"

    # AB24 + RV7: unrecorded media and unmarked work folders stay untouched.
    assert unrecorded_src.exists() and unrecorded_src.read_bytes() == b"UNRECORDED-SOURCE"
    assert unrecorded_clip.exists() and unrecorded_clip.read_bytes() == b"UNRECORDED-CLIP"
    assert unmarked_clip_job_file.exists() and unmarked_clip_job_file.read_bytes() == b"UNMARKED-WORK"
    assert unrecorded_pub_job_file.exists() and unrecorded_pub_job_file.read_text(encoding="utf-8") == '{"owner": "studio"}'

    # Known PUBLIKCLIP_HOME user data (including AH12 llm-cache) is removed;
    # protected app folders, Studio db.sqlite3, and user file stay.
    for gone_pub in (
        pub_home / "llm-cache",
        pub_home / "secrets.json",
        pub_home / "publik.json",
        pub_home / "publik-status.json",
        pub_home / "instagram.json",
        pub_home / "app-settings.json",
        pub_home / "onboarded",
    ):
        assert not gone_pub.exists(), f"Expected wipe to remove {gone_pub}"
    for kept_pub in (
        pub_home / "models" / "keep.txt",
        pub_home / "env" / "keep.txt",
        pub_home / "env-autoclip" / "keep.txt",
        pub_home / "bin" / "keep.txt",
        studio_db,
        pub_user_file,
    ):
        assert kept_pub.exists(), f"Expected wipe to keep {kept_pub}"
    assert studio_db.read_bytes() == b"SQLite format 3\x00studio-sessions"

    # Unrelated user files stayed untouched AND are reported in stayed[].
    assert user_note.exists() and user_note.read_text(encoding="utf-8") == "Keep my notes\n"
    assert user_receipt.exists() and user_receipt.read_text(encoding="utf-8") == "Keep my receipt\n"
    assert unrelated_in_data.exists() and unrelated_in_data.read_bytes() == b"PERSONAL"

    removed = res.get("removed")
    assert isinstance(removed, list) and len(removed) >= 1
    for r_item in removed:
        r_raw = str(r_item)
        r_str = r_raw.replace("\\", "/")
        assert _is_relative_display_path(r_raw), f"removed path must be relative: {r_item!r}"
        assert any(
            r_str == root or r_str.startswith(f"{root}/")
            for root in (home.name, data_dir.name, pub_home.name)
        ), f"removed path must be headed by containing folder name: {r_item!r}"

    stayed = res.get("stayed")
    assert isinstance(stayed, list) and len(stayed) >= 2
    for item in stayed:
        assert isinstance(item, dict)
        assert isinstance(item.get("reason"), str) and item["reason"].strip()
        p_raw = str(item.get("path", ""))
        p_str = p_raw.replace("\\", "/")
        assert _is_relative_display_path(p_raw), f"stayed path must be relative: {item}"
        assert any(
            p_str == root or p_str.startswith(f"{root}/")
            for root in (home.name, data_dir.name, pub_home.name)
        ), f"stayed path must be headed by containing folder name: {item}"

    # Unrelated user files in bot home and data_dir are listed in stayed.
    _find_stayed(stayed, f"{home.name}/personal_notes.txt")
    _find_stayed(stayed, f"{home.name}/tax_2026")
    _find_stayed(stayed, f"{data_dir.name}/my_personal_video.mov")

    # AB24 + RV7: unrecorded media and unmarked work folders are listed in stayed.
    _find_stayed(stayed, f"{data_dir.name}/sources/unrecorded_src.mp4")
    _find_stayed(stayed, f"{data_dir.name}/clips/unrecorded_clip.mp4")
    assert any(
        str(item.get("path", "")).replace("\\", "/")
        in (f"{data_dir.name}/clip_jobs/unmarked_job", f"{data_dir.name}/clip_jobs/unmarked_job/item.bin")
        for item in stayed
        if isinstance(item, dict)
    ), f"unmarked clip_jobs entry missing from stayed={stayed}"
    _find_stayed(stayed, f"{pub_home.name}/jobs/personal-studio-job")

    # AH12: models, bin, env, env-autoclip stay with reason "part of the app";
    # db.sqlite3 stays with reason "Studio work, delete it in Studio".
    for app_dir in ("models", "bin", "env", "env-autoclip"):
        entry = _find_stayed(stayed, f"{pub_home.name}/{app_dir}")
        assert entry["reason"] == "part of the app", f"Unexpected reason for {app_dir}: {entry}"
    db_entry = _find_stayed(stayed, f"{pub_home.name}/db.sqlite3")
    assert db_entry["reason"] == "Studio work, delete it in Studio", f"Unexpected reason for db.sqlite3: {db_entry}"

    # Outside symlink targets were NEVER touched.
    assert outside_file.exists() and outside_file.read_text(encoding="utf-8") == "SAFE-OUTSIDE-FILE\n"
    assert outside_dir_file.exists() and outside_dir_file.read_text(encoding="utf-8") == "SAFE-OUTSIDE-DIR\n"

    # Repeat wipe --confirm DELETE succeeds idempotently.
    res_rep = kit.run_hook(home, ["wipe", "--confirm", "DELETE"], publikclip_home=pub_home)
    assert res_rep["ok"] is True

    # Empty new home wipe --confirm DELETE succeeds cleanly.
    empty_home = tmp_path / "empty-wipe-home"
    res_emp = kit.run_hook(empty_home, ["wipe", "--confirm", "DELETE"])
    assert res_emp["ok"] is True
