"""Real bridge CLI + real SQLite tests for AB11a ("Undo a drop").

Driven strictly from autoclip/docs/INVARIANTS.md (AB11, AB11a).
Every test invokes the real `autoclip app clip-set ...` command via `apphookkit.run_hook`
against a real SQLite `state.db` file on disk.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st

import abkit
import apphookkit as kit
from autoclip import appbridge, config


def _read_three(db_path: Path, clip_id: str) -> tuple[str | None, str | None, str | None]:
    """Read the three stored things named by AB11a:
    (clips.status, kv['clip_hold:<id>'], kv['exclude_reason:<id>']).
    """
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("SELECT status FROM clips WHERE id = ?", (clip_id,)).fetchone()
        status = row[0] if row else None
        hold_row = conn.execute(
            "SELECT value FROM kv WHERE key = ?", (f"clip_hold:{clip_id}",)
        ).fetchone()
        excl_row = conn.execute(
            "SELECT value FROM kv WHERE key = ?", (f"exclude_reason:{clip_id}",)
        ).fetchone()
        return (
            status,
            hold_row[0] if hold_row else None,
            excl_row[0] if excl_row else None,
        )
    finally:
        conn.close()


def _read_kv(db_path: Path, key: str) -> str | None:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _set_kv(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES (?,?)", (key, value))
    conn.commit()


def _seed_home_with_campaign(tmp_path: Path, name: str = "home") -> tuple[Path, sqlite3.Connection]:
    home = tmp_path / name
    _cfg, conn = kit.seed_real_home(home)
    kit.seed_campaign(conn, cid="camp-1", title="Test Campaign", platforms=["instagram", "youtube"])
    return home, conn


def _make_real_mp4(path: Path) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required on PATH to build a real clip-queue fixture"
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc2=size=360x640:rate=2:duration=4",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-g", "4", "-movflags", "+faststart",
        "-c:a", "aac", "-b:a", "32k", "-shortest",
        str(path),
    ]
    with abkit.REAL_POPEN(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        _, stderr = proc.communicate(timeout=60)
    assert proc.returncode == 0, f"ffmpeg failed generating fixture: {stderr}"
    return path


def _write_render_proof(video_path: Path) -> Path:
    sha = hashlib.sha256(video_path.read_bytes()).hexdigest()
    proof = video_path.with_suffix(".evidence.json")
    proof.write_text(
        json.dumps(
            {
                "clip_sha256": sha,
                "layers": [
                    {
                        "type": "text_info",
                        "name": "hook_overlay",
                        "role": "hook_overlay",
                        "adds_info": True,
                        "start_s": 0.0,
                        "end_s": 2.4,
                        "text": "Headline that explains the clip",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return proof


def _clip_set(home: Path, clip_id: str, action: str, account: str | None = None) -> dict[str, Any]:
    argv = ["clip-set", "--id", clip_id, "--action", action]
    if account is not None:
        argv.extend(["--account", account])
    return kit.run_hook(home, argv)


# ---------------------------------------------------------------------------
# 1. Every starting status: drop then undo_drop is the identity on the 3 things
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind",
    ["ready", "held_by_hand", "failed", "excluded_by_bot", "own_clip"],
)
def test_ab11a_drop_then_undo_is_identity_for_every_starting_status(tmp_path: Path, kind: str):
    home, conn = _seed_home_with_campaign(tmp_path, f"home-{kind}")
    clip_id = f"clip-{kind}"
    try:
        if kind == "ready":
            kit.seed_clip(conn, home, clip_id=clip_id, campaign_id="camp-1", status="ready")
        elif kind == "held_by_hand":
            kit.seed_clip(conn, home, clip_id=clip_id, campaign_id="camp-1", status="excluded")
            _set_kv(
                conn,
                f"clip_hold:{clip_id}",
                json.dumps({"reason": "owner review", "ts": "2026-12-28T00:00:00Z", "by": "owner"}),
            )
        elif kind == "failed":
            kit.seed_clip(conn, home, clip_id=clip_id, campaign_id="camp-1", status="failed")
        elif kind == "excluded_by_bot":
            kit.seed_clip(conn, home, clip_id=clip_id, campaign_id="camp-1", status="excluded")
            _set_kv(conn, f"exclude_reason:{clip_id}", "bot_qc: blurry subtitles")
        elif kind == "own_clip":
            conn.close()
            own_file = _make_real_mp4(tmp_path / "my-own-clip.mp4")
            missing_proof = kit.run_hook(
                home,
                ["clip-queue", "--file", str(own_file), "--account", "ig1"],
            )
            assert missing_proof["ok"] is False and missing_proof["code"] == "render_proof_missing", (
                f"AB25 violation: clip-queue without render proof must fail with render_proof_missing: {missing_proof}"
            )
            _write_render_proof(own_file)
            queued = kit.run_hook(
                home,
                ["clip-queue", "--file", str(own_file), "--account", "ig1"],
            )
            assert queued["ok"] is True, f"clip-queue failed for own clip: {queued}"
            clip_id = queued["clip_id"]
            conn = None
    finally:
        if conn is not None:
            conn.close()

    db_path = home / "state.db"
    before = _read_three(db_path, clip_id)
    if kind == "own_clip":
        assert before[0] == "unpaid", f"expected queued own clip to start as 'unpaid', got {before}"

    dropped = _clip_set(home, clip_id, "drop")
    assert dropped["ok"] is True, f"drop failed for {kind}: {dropped}"
    mid = _read_three(db_path, clip_id)
    assert mid[0] == "excluded", f"expected dropped status='excluded', got {mid}"
    assert mid[1] is None, f"drop should clear clip_hold, got {mid}"

    undone = _clip_set(home, clip_id, "undo_drop")
    assert undone["ok"] is True, f"undo_drop failed for {kind}: {undone}"
    after = _read_three(db_path, clip_id)
    assert after == before, f"AB11a identity violated for {kind}: before={before} after={after}"


# ---------------------------------------------------------------------------
# 2. Second drop keeps the first memory
# ---------------------------------------------------------------------------


def test_ab11a_second_drop_keeps_first_memory(tmp_path: Path):
    home, conn = _seed_home_with_campaign(tmp_path, "second-drop")
    clip_id = "clip-second-drop"
    try:
        kit.seed_clip(conn, home, clip_id=clip_id, campaign_id="camp-1", status="excluded")
        _set_kv(
            conn,
            f"clip_hold:{clip_id}",
            json.dumps({"reason": "check hook", "ts": "2026-12-28T01:00:00Z"}),
        )
        _set_kv(conn, f"exclude_reason:{clip_id}", "original_note")
    finally:
        conn.close()

    db_path = home / "state.db"
    original = _read_three(db_path, clip_id)

    d1 = _clip_set(home, clip_id, "drop")
    assert d1["ok"] is True, d1
    d2 = _clip_set(home, clip_id, "drop")
    assert d2["ok"] is True, d2

    u = _clip_set(home, clip_id, "undo_drop")
    assert u["ok"] is True, u
    assert _read_three(db_path, clip_id) == original


# ---------------------------------------------------------------------------
# 3. Undo twice & undo without a drop -> not_dropped, changes nothing
# ---------------------------------------------------------------------------


def test_ab11a_undo_twice_and_undo_without_drop_return_not_dropped_and_change_nothing(tmp_path: Path):
    home, conn = _seed_home_with_campaign(tmp_path, "undo-twice")
    try:
        kit.seed_clip(conn, home, clip_id="clip-never", campaign_id="camp-1", status="ready")
        kit.seed_clip(conn, home, clip_id="clip-once", campaign_id="camp-1", status="failed")
    finally:
        conn.close()

    db_path = home / "state.db"

    # Undo without a drop
    before_never = _read_three(db_path, "clip-never")
    r_never = _clip_set(home, "clip-never", "undo_drop")
    assert r_never["ok"] is False
    assert r_never["code"] == "not_dropped", r_never
    assert _read_three(db_path, "clip-never") == before_never

    # Drop -> undo -> undo again
    before_once = _read_three(db_path, "clip-once")
    assert _clip_set(home, "clip-once", "drop")["ok"] is True
    assert _clip_set(home, "clip-once", "undo_drop")["ok"] is True
    assert _read_three(db_path, "clip-once") == before_once

    r_twice = _clip_set(home, "clip-once", "undo_drop")
    assert r_twice["ok"] is False
    assert r_twice["code"] == "not_dropped", r_twice
    assert _read_three(db_path, "clip-once") == before_once


# ---------------------------------------------------------------------------
# 4. File gone before undo_drop -> refuses with file_missing, DB untouched
# ---------------------------------------------------------------------------


def test_ab11a_file_gone_refuses_undo_and_leaves_db_unchanged(tmp_path: Path):
    home, conn = _seed_home_with_campaign(tmp_path, "file-gone")
    try:
        clip_path = kit.seed_clip(conn, home, clip_id="clip-gone", campaign_id="camp-1", status="ready")
    finally:
        conn.close()

    db_path = home / "state.db"
    assert _clip_set(home, "clip-gone", "drop")["ok"] is True
    dropped_state = _read_three(db_path, "clip-gone")

    # Remove the video file on disk
    clip_path.unlink()
    assert not clip_path.exists()

    res = _clip_set(home, "clip-gone", "undo_drop")
    assert res["ok"] is False, f"expected refusal when clip file is gone: {res}"
    assert res["code"] == "file_missing", res
    assert _read_three(db_path, "clip-gone") == dropped_state


# ---------------------------------------------------------------------------
# 5. Two clips and two accounts at once -> independent undo memories
# ---------------------------------------------------------------------------


def test_ab11a_two_clips_and_two_accounts_at_once_stay_independent(tmp_path: Path):
    home, conn = _seed_home_with_campaign(tmp_path, "two-clips")
    try:
        kit.seed_clip(conn, home, clip_id="clip-a", campaign_id="camp-1", platform="instagram", status="ready")
        kit.seed_clip(conn, home, clip_id="clip-b", campaign_id="camp-1", platform="youtube", status="excluded")
        _set_kv(conn, "clip_hold:clip-b", json.dumps({"reason": "yt review", "ts": "2026-12-28T00:00:00Z"}))
    finally:
        conn.close()

    db_path = home / "state.db"
    before_a = _read_three(db_path, "clip-a")
    before_b = _read_three(db_path, "clip-b")

    # Mark ready clip-a post_next on ig1; keep clip-b held on yt1
    assert _clip_set(home, "clip-a", "post_next", account="ig1")["ok"] is True

    # Drop both
    assert _clip_set(home, "clip-a", "drop")["ok"] is True
    assert _clip_set(home, "clip-b", "drop")["ok"] is True
    dropped_b = _read_three(db_path, "clip-b")

    # Undo only clip-a -> clip-a restored, clip-b still dropped
    assert _clip_set(home, "clip-a", "undo_drop")["ok"] is True
    assert _read_three(db_path, "clip-a") == before_a
    assert _read_three(db_path, "clip-b") == dropped_b

    # Undo clip-b -> clip-b restored, clip-a untouched, post_next not restored
    assert _clip_set(home, "clip-b", "undo_drop")["ok"] is True
    assert _read_three(db_path, "clip-b") == before_b
    assert _read_three(db_path, "clip-a") == before_a
    assert _read_kv(db_path, "post_next:ig1") != "clip-a"
    assert _read_kv(db_path, "post_next:yt1") != "clip-b"


# ---------------------------------------------------------------------------
# 6. A "post next" mark is NOT restored on undo_drop
# ---------------------------------------------------------------------------


def test_ab11a_post_next_mark_is_not_restored_after_drop_and_undo(tmp_path: Path):
    home, conn = _seed_home_with_campaign(tmp_path, "post-next")
    try:
        kit.seed_clip(conn, home, clip_id="clip-pn", campaign_id="camp-1", platform="instagram", status="ready")
    finally:
        conn.close()

    db_path = home / "state.db"
    before = _read_three(db_path, "clip-pn")

    pn_acct = _clip_set(home, "clip-pn", "post_next", account="ig1")
    assert pn_acct["ok"] is True, pn_acct
    assert _read_kv(db_path, "post_next:ig1") == "clip-pn"

    pn_any = _clip_set(home, "clip-pn", "post_next")
    assert pn_any["ok"] is True, pn_any
    assert _read_kv(db_path, "post_next:*") == "clip-pn"

    assert _clip_set(home, "clip-pn", "drop")["ok"] is True
    assert _read_kv(db_path, "post_next:ig1") is None
    assert _read_kv(db_path, "post_next:*") is None

    assert _clip_set(home, "clip-pn", "undo_drop")["ok"] is True
    assert _read_three(db_path, "clip-pn") == before
    assert _read_kv(db_path, "post_next:ig1") is None
    assert _read_kv(db_path, "post_next:*") is None


# ---------------------------------------------------------------------------
# 7. A clip whose post is already out
# ---------------------------------------------------------------------------


def test_ab11a_clip_whose_post_is_already_out(tmp_path: Path):
    home, conn = _seed_home_with_campaign(tmp_path, "already-posted")
    try:
        kit.seed_clip(conn, home, clip_id="clip-out", campaign_id="camp-1", platform="instagram", status="posted")
        kit.seed_post(conn, clip_id="clip-out", account_id="ig1", platform="instagram", status="published")
    finally:
        conn.close()

    db_path = home / "state.db"
    before = _read_three(db_path, "clip-out")

    d = _clip_set(home, "clip-out", "drop")
    if d["ok"] is False:
        # Bridge refuses dropping an already-posted clip -> state unchanged and undo_drop says not_dropped
        assert _read_three(db_path, "clip-out") == before
        u = _clip_set(home, "clip-out", "undo_drop")
        assert u["ok"] is False
        assert u["code"] == "not_dropped", u
        assert _read_three(db_path, "clip-out") == before
    else:
        # If drop succeeded, undo_drop MUST still restore the exact original posted triple
        u = _clip_set(home, "clip-out", "undo_drop")
        assert u["ok"] is True, u
        assert _read_three(db_path, "clip-out") == before


# ---------------------------------------------------------------------------
# 8. Fixed-seed Hypothesis sequence test against a small model
# ---------------------------------------------------------------------------


@seed(20261228)
@settings(
    max_examples=25,
    deadline=None,
    database=None,
)
@given(
    start_kind=st.sampled_from(["ready", "held", "failed", "bot_excluded"]),
    actions=st.lists(
        st.sampled_from(["drop", "undo_drop", "hold", "approve", "retry", "post_next"]),
        min_size=2,
        max_size=8,
    ),
)
def test_ab11a_fixed_seed_hypothesis_sequence_matches_model(
    start_kind: str,
    actions: list[str],
):
    with tempfile.TemporaryDirectory(prefix="undo-hyp-") as td:
        root = Path(td)
        home, conn = _seed_home_with_campaign(root, "home")
        clip_id = "clip-hyp"
        try:
            if start_kind == "ready":
                kit.seed_clip(conn, home, clip_id=clip_id, campaign_id="camp-1", status="ready")
            elif start_kind == "held":
                kit.seed_clip(conn, home, clip_id=clip_id, campaign_id="camp-1", status="excluded")
                _set_kv(conn, f"clip_hold:{clip_id}", json.dumps({"reason": "hand hold", "ts": "2026-12-28T00:00:00Z"}))
            elif start_kind == "failed":
                kit.seed_clip(conn, home, clip_id=clip_id, campaign_id="camp-1", status="failed")
            else:
                kit.seed_clip(conn, home, clip_id=clip_id, campaign_id="camp-1", status="excluded")
                _set_kv(conn, f"exclude_reason:{clip_id}", "bot_filter: low score")
        finally:
            conn.close()

        cfg = config.load(home)
        db_path = home / "state.db"

        # Small model of AB11 + AB11a
        cur_three = _read_three(db_path, clip_id)
        drop_memory: tuple[str | None, str | None, str | None] | None = None
        post_next_mark: str | None = None

        for act in actions:
            argv = ["clip-set", "--id", clip_id, "--action", act]
            if act == "post_next":
                argv.extend(["--account", "ig1"])
            res = appbridge.dispatch(cfg, argv)
            after_three = _read_three(db_path, clip_id)
            after_pn = _read_kv(db_path, "post_next:ig1")

            if act == "drop":
                assert res["ok"] is True, f"drop failed after {actions}: {res}"
                if drop_memory is None:
                    drop_memory = cur_three
                assert after_three[0] == "excluded"
                assert after_three[1] is None
                assert after_pn is None
                post_next_mark = None
                cur_three = after_three

            elif act == "undo_drop":
                if drop_memory is None:
                    assert res["ok"] is False, f"expected not_dropped when drop_memory is None: {res}"
                    assert res["code"] == "not_dropped", res
                    assert after_three == cur_three
                    assert after_pn == post_next_mark
                else:
                    assert res["ok"] is True, f"expected undo_drop to succeed: {res}"
                    assert after_three == drop_memory, f"identity mismatch: got {after_three}, expected {drop_memory}"
                    assert after_pn is None, f"post_next must never be restored by undo_drop, got {after_pn}"
                    cur_three = drop_memory
                    drop_memory = None
                    post_next_mark = None

            elif act == "hold":
                if cur_three[0] == "ready":
                    assert res["ok"] is True, res
                    assert after_three[0] == "excluded"
                    assert after_three[1] is not None
                    assert after_pn is None
                    drop_memory = None
                    post_next_mark = None
                    cur_three = after_three
                else:
                    assert res["ok"] is False, res
                    assert after_three == cur_three
                    assert after_pn == post_next_mark

            elif act == "approve":
                if cur_three[0] == "ready" or cur_three[1] is not None:
                    assert res["ok"] is True, res
                    assert after_three[0] == "ready"
                    assert after_three[1] is None
                    assert after_three[2] is None
                    drop_memory = None
                    cur_three = after_three
                else:
                    assert res["ok"] is False, res
                    assert after_three == cur_three
                    assert after_pn == post_next_mark

            elif act == "retry":
                if res["ok"] is True:
                    assert after_three[0] == "ready"
                    assert after_three[1] is None
                    assert after_three[2] is None
                    drop_memory = None
                    cur_three = after_three
                else:
                    assert after_three == cur_three
                    assert after_pn == post_next_mark

            elif act == "post_next":
                if res["ok"] is True:
                    assert after_pn == clip_id
                    post_next_mark = clip_id
                    if after_three != cur_three:
                        drop_memory = None
                        cur_three = after_three
                else:
                    assert after_three == cur_three
                    assert after_pn == post_next_mark
