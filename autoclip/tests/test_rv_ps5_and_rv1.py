"""Contract tests for PS5 (reserved accounts, Studio/unpaid moves, approve/retry), AD23, and RV1."""
from __future__ import annotations

import hashlib
import itertools
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from ab_editable_kit import make_real_mp4
from autoclip import cli, db, loop, unpaid
from autoclip.post import browser, instagram
from unpaidkit import LICENCE, VISIBLE, World, account

_PROP_COUNTER = itertools.count(1)


def _bridge(capsys, *args: str) -> dict[str, Any]:
    capsys.readouterr()
    rc = cli.main(["app", *args])
    out = capsys.readouterr()
    assert rc == 0, (args, rc, out)
    lines = [ln for ln in out.out.splitlines() if ln.strip()]
    assert len(lines) == 1, f"Expected single JSON line for {args}: {out.out!r}"
    return json.loads(lines[0])


def _write_evidence(video_path: Path, layers: list[dict[str, Any]] | None = None) -> Path:
    digest = hashlib.sha256(video_path.read_bytes()).hexdigest()
    ev_path = video_path.with_suffix(".evidence.json")
    ev_path.write_text(
        json.dumps({"clip_sha256": digest, "layers": VISIBLE if layers is None else layers}),
        encoding="utf-8",
    )
    return ev_path


def _queue_studio_clip(
    world: World,
    capsys,
    *,
    name: str,
    acct: str,
    title: str,
    campaign: str | None = None,
    pattern: str = "bars_a",
) -> str:
    video = make_real_mp4(world.dir / f"{name}.mp4", duration_s=16, pattern=pattern)
    _write_evidence(video)
    args = ["clip-queue", "--file", str(video), "--account", acct, "--title", title]
    if campaign is not None:
        args.extend(["--campaign", campaign])
    res = _bridge(capsys, *args)
    assert res["ok"] is True, res
    cid = str(res["clip_id"])
    world.names[hashlib.sha256(video.read_bytes()).hexdigest()] = cid
    return cid


def _db_snapshot(db_path: Path) -> dict[str, list[tuple[Any, ...]]]:
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        snap: dict[str, list[tuple[Any, ...]]] = {}
        for tbl in tables:
            snap[tbl] = sorted(conn.execute(f'SELECT * FROM "{tbl}"').fetchall(), key=repr)
        return snap
    finally:
        conn.close()


def _rewrite_accounts_yaml(home: Path, updater) -> None:
    cfg_path = home / "accounts.yaml"
    doc = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    updater(doc)
    cfg_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# PS5 + AD23: Studio clip move via post_next, refused moves, approve/retry
# ---------------------------------------------------------------------------


@pytest.mark.allow_ffmpeg
def test_ps5_studio_clip_move_with_post_next_posts_once_on_new_account(
    make_env, monkeypatch, tmp_path, capsys
) -> None:
    world = World(
        make_env,
        monkeypatch,
        tmp_path,
        [
            account("ig1", "instagram", active_hours="00:00-23:59"),
            account("yt1", "youtube", active_hours="00:00-23:59"),
        ],
        fake_desk=False,
    )
    try:
        cid = _queue_studio_clip(world, capsys, name="studio_move", acct="ig1", title="Sharp knife technique")
        assert db.kv_get(world.conn, f"unpaid_clip:{cid}") is not None

        moved = _bridge(capsys, "clip-set", "--id", cid, "--action", "post_next", "--account", "yt1")
        assert moved["ok"] is True, moved

        assert db.kv_get(world.conn, f"post_reserved:{cid}") == "yt1"
        unpaid_rec = json.loads(db.kv_get(world.conn, f"unpaid_clip:{cid}") or "{}")
        assert unpaid_rec.get("account") == "yt1"

        world.run(hours=12, step_min=30, stages=("post",))
        tries = world.tries(cid)
        assert len(tries) == 1, f"Expected exactly 1 post attempt, got {tries}"
        assert tries[0]["account"] == "yt1"
        assert tries[0]["platform"] == "youtube"
        assert len(world.live(cid)) == 1
        assert world.live(cid)[0]["account"] == "yt1"
        assert world.rows("SELECT status FROM clips WHERE id=?", (cid,)) == [("posted",)]
    finally:
        world.conn.close()


@pytest.mark.allow_ffmpeg
def test_ps5_refused_move_when_other_platform_changes_caption_leaves_db_untouched(
    make_env, monkeypatch, tmp_path, capsys
) -> None:
    world = World(
        make_env,
        monkeypatch,
        tmp_path,
        [
            account("ig1", "instagram", active_hours="00:00-23:59"),
            account("yt1", "youtube", active_hours="00:00-23:59"),
        ],
        fake_desk=False,
    )
    try:
        cid_ig = _queue_studio_clip(world, capsys, name="ig_tags_only", acct="ig1", title="#cooking #kitchen")
        assert unpaid.fitted("instagram", "#cooking #kitchen") == "#cooking #kitchen"
        assert unpaid.fitted("youtube", "#cooking #kitchen") is None

        before_db = _db_snapshot(world.cfg.home / "state.db")
        res = _bridge(capsys, "clip-set", "--id", cid_ig, "--action", "post_next", "--account", "yt1")
        after_db = _db_snapshot(world.cfg.home / "state.db")

        assert res["ok"] is False, f"Expected move from ig1 (#cooking #kitchen) to yt1 to be refused, got {res}"
        assert before_db == after_db, "Refused move must not change anything in the database"
    finally:
        world.conn.close()


def test_ps5_refused_move_of_warmup_clip_leaves_db_untouched(
    make_env, monkeypatch, tmp_path, capsys
) -> None:
    world = World(
        make_env,
        monkeypatch,
        tmp_path,
        [
            account("ig1", "instagram", active_hours="00:00-23:59"),
            account("ig2", "instagram", active_hours="00:00-23:59"),
        ],
        fake_desk=False,
    )
    try:
        made = world.add_unpaid("warmup_1", "ig1", before_paid=True)
        before_db = _db_snapshot(world.cfg.home / "state.db")

        res = _bridge(capsys, "clip-set", "--id", made.id, "--action", "post_next", "--account", "ig2")
        after_db = _db_snapshot(world.cfg.home / "state.db")

        assert res["ok"] is False, res
        assert res.get("code") == "wrong_account", res
        assert before_db == after_db, "Refused warm-up move must not change anything in the database"
    finally:
        world.conn.close()


@pytest.mark.allow_ffmpeg
@pytest.mark.parametrize("reason_kind", ["removed", "paused", "posting_off"])
@pytest.mark.parametrize("action", ["approve", "retry"])
def test_ps5_approve_and_retry_on_ready_clip_with_unavailable_reserved_account(
    make_env, monkeypatch, tmp_path, capsys, reason_kind: str, action: str
) -> None:
    world = World(
        make_env,
        monkeypatch,
        tmp_path,
        [
            account("ig1", "instagram", active_hours="00:00-23:59"),
            account("ig2", "instagram", active_hours="00:00-23:59"),
            account("yt1", "youtube", active_hours="00:00-23:59"),
        ],
        fake_desk=False,
    )
    try:
        world.campaign("camp_ig", "instagram")
        cid = _queue_studio_clip(
            world,
            capsys,
            name=f"r_{reason_kind}_{action}",
            acct="ig1",
            title="Kitchen tour",
            campaign="camp_ig",
        )
        assert world.rows("SELECT status FROM clips WHERE id=?", (cid,)) == [("ready",)]

        if reason_kind == "removed":
            _rewrite_accounts_yaml(
                world.cfg.home,
                lambda d: d["accounts"].__setitem__(
                    slice(None), [a for a in d["accounts"] if a["id"] != "ig1"]
                ),
            )
        elif reason_kind == "paused":
            _rewrite_accounts_yaml(
                world.cfg.home,
                lambda d: [a.update({"active": False}) for a in d["accounts"] if a["id"] == "ig1"],
            )
        elif reason_kind == "posting_off":
            _rewrite_accounts_yaml(
                world.cfg.home,
                lambda d: [a.update({"posting": False}) for a in d["accounts"] if a["id"] == "ig1"],
            )

        status_res = _bridge(capsys, "status")
        assert status_res["ok"] is True, status_res
        stored = status_res["desk"]["stored_clips"]
        entry = next((c for c in stored if str(c.get("clip_id")) == cid), None)
        assert entry is not None, f"Clip {cid} missing from stored_clips: {stored}"
        assert entry["state"] == "held", entry
        assert entry["why_code"] == "reserved_account", entry

        before_db = _db_snapshot(world.cfg.home / "state.db")
        res = _bridge(capsys, "clip-set", "--id", cid, "--action", action)
        after_db = _db_snapshot(world.cfg.home / "state.db")

        assert res["ok"] is False, f"Expected {action} to refuse for {reason_kind}, got {res}"
        assert res.get("code") == "reserved_account", res
        assert before_db == after_db, f"{action} on ready clip with {reason_kind} account must not change DB"
    finally:
        world.conn.close()


@seed(20261228)
@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    clip_kind=st.sampled_from(["unpaid", "warmup", "paid_ready"]),
    target_state=st.sampled_from(["ok", "missing", "paused", "posting_off"]),
    caption_kind=st.sampled_from(["clean", "tags_only"]),
    src_platform=st.sampled_from(["instagram", "youtube"]),
    dst_platform=st.sampled_from(["instagram", "youtube"]),
    action=st.sampled_from(["approve", "retry"]),
)
def test_ps5_property_moves_and_unavailable_reservations(
    make_env,
    monkeypatch,
    tmp_path_factory,
    capsys,
    clip_kind: str,
    target_state: str,
    caption_kind: str,
    src_platform: str,
    dst_platform: str,
    action: str,
) -> None:
    run_id = next(_PROP_COUNTER)
    tmp_path = tmp_path_factory.mktemp(f"ps5_prop_{run_id}")
    src_id = "acc_src"
    dst_id = "acc_dst"
    accounts = [account(src_id, src_platform, active_hours="00:00-23:59")]
    if target_state != "missing":
        dst_acc = account(dst_id, dst_platform, active_hours="00:00-23:59")
        if target_state == "paused":
            dst_acc["active"] = False
        elif target_state == "posting_off":
            dst_acc["posting"] = False
        accounts.append(dst_acc)

    world = World(make_env, monkeypatch, tmp_path, accounts, name=f"home_{run_id}", fake_desk=False)
    try:
        if clip_kind == "paid_ready":
            camp_id = world.campaign(f"c_{run_id}", src_platform)
            cid = world.add_paid(f"paid_{run_id}", platform=src_platform, campaign=camp_id)
            assert _bridge(capsys, "clip-set", "--id", cid, "--action", "post_next", "--account", src_id)["ok"] is True
            clip_caption = None
        else:
            if caption_kind == "tags_only" and src_platform == "instagram":
                cap = "#cooking #kitchen"
                lic = "#cooking"
            else:
                cap = f"Kitchen story\n\n{LICENCE}"
                lic = LICENCE
            made = world.add_unpaid(
                f"u_{run_id}",
                src_id,
                caption=cap,
                title="Kitchen story",
                tags=[],
                licence=lic,
                before_paid=(clip_kind == "warmup"),
            )
            cid = made.id
            clip_caption = cap

        before_db = _db_snapshot(world.cfg.home / "state.db")
        res = _bridge(capsys, "clip-set", "--id", cid, "--action", "post_next", "--account", dst_id)
        after_db = _db_snapshot(world.cfg.home / "state.db")

        if res["ok"]:
            assert clip_kind != "warmup", "Warm-up / before-paid clip must never move to another account"
            assert target_state != "missing", "Missing target account must not succeed"
            assert db.kv_get(world.conn, f"post_reserved:{cid}") == dst_id
            if clip_kind == "unpaid":
                assert clip_caption is not None
                assert unpaid.fitted(dst_platform, clip_caption) == clip_caption
                rec = json.loads(db.kv_get(world.conn, f"unpaid_clip:{cid}") or "{}")
                assert rec.get("account") == dst_id

            if clip_kind == "paid_ready" and target_state in ("paused", "posting_off"):
                snap2 = _db_snapshot(world.cfg.home / "state.db")
                act_res = _bridge(capsys, "clip-set", "--id", cid, "--action", action)
                assert act_res["ok"] is False and act_res.get("code") == "reserved_account", act_res
                assert snap2 == _db_snapshot(world.cfg.home / "state.db")
        else:
            assert before_db == after_db, f"Refused post_next mutated DB: {res}"
            if clip_kind == "warmup" and target_state != "missing":
                assert res.get("code") == "wrong_account", res
    finally:
        world.conn.close()


# ---------------------------------------------------------------------------
# RV1: Refused Instagram identity never starves other accounts
# ---------------------------------------------------------------------------


def test_rv1_refused_instagram_identity_does_not_starve_other_account_and_retries_after_wait(
    make_env, monkeypatch, tmp_path
) -> None:
    world = World(
        make_env,
        monkeypatch,
        tmp_path,
        [
            account("ig1", "instagram", active_hours="00:00-23:59"),
            account("yt1", "youtube", active_hours="00:00-23:59"),
        ],
        fake_desk=True,
    )
    try:
        # Advance into the afternoon/evening so both accounts' scheduled slots are open now.
        world.clock.advance(timedelta(hours=10))
        # Give yt1 a recent post from yesterday so ig1 is picked ahead of yt1 on call 1.
        world.already_posted("yt1", days_ago=1)
        ig_cid = world.add_paid("ig_clip", platform="instagram")
        yt_cid = world.add_paid("yt_clip", platform="youtube")

        ig_calls: list[datetime] = []
        refuse_ig = {"enabled": True}
        real_upload_reel = world.site.upload_reel

        def flaky_upload_reel(ctx, page, *, video, caption, mark_unknown, **kwargs):
            ig_calls.append(world.now)
            if refuse_ig["enabled"]:
                raise browser.StepError(f"{instagram.IDENTITY_REFUSED}expected @ig1, got @someone_else")
            return real_upload_reel(ctx, page, video=video, caption=caption, mark_unknown=mark_unknown, **kwargs)

        monkeypatch.setattr(instagram, "upload_reel", flaky_upload_reel)

        # Call 1 and Call 2: ig1 refuses identity on call 1, and yt1 posts within two post_stage calls.
        loop.post_stage(world.conn, world.cfg)
        loop.post_stage(world.conn, world.cfg)

        assert len(ig_calls) == 1, f"Expected ig1 to be attempted once, got ig_calls={ig_calls}"
        assert len(world.live(yt_cid)) == 1, "Other account yt1 must post within two post_stage calls"
        assert world.live(yt_cid)[0]["account"] == "yt1"

        # Refused clip stays ready and keeps its try.
        assert world.rows("SELECT status FROM clips WHERE id=?", (ig_cid,)) == [("ready",)]
        assert int(db.kv_get(world.conn, f"post_attempts:{ig_cid}:ig1") or "0") == 0

        retry_after_raw = db.kv_get(world.conn, "retry_after:ig1")
        assert retry_after_raw is not None, "Expected retry_after:ig1 to be set after Instagram identity refusal"
        expected_retry = ig_calls[0] + timedelta(minutes=int(loop.RETRY_WAIT_MIN))
        assert datetime.fromisoformat(retry_after_raw) == expected_retry

        # Wait past the machine-wide gap from yt1's real post so ig1 is tried a second time.
        wait_min = int(loop.RETRY_WAIT_MIN)
        world.clock.advance(timedelta(minutes=max(wait_min, 35)))
        loop.post_stage(world.conn, world.cfg)
        assert len(ig_calls) == 2, f"ig1 was not retried after wait elapsed: {ig_calls}"
        assert world.rows("SELECT status FROM clips WHERE id=?", (ig_cid,)) == [("ready",)]
        assert int(db.kv_get(world.conn, f"post_attempts:{ig_cid}:ig1") or "0") == 0

        # Now no other account posted, so test the exact RETRY_WAIT_MIN boundary on ig1 alone:
        # BEFORE RETRY_WAIT_MIN minutes: ig1 must NOT be tried again yet.
        world.clock.advance(timedelta(minutes=wait_min - 1))
        loop.post_stage(world.conn, world.cfg)
        assert len(ig_calls) == 2, f"ig1 was retried before {wait_min}m wait elapsed: {ig_calls}"

        # AFTER RETRY_WAIT_MIN minutes: ig1 MUST be tried again (3rd refusal) and clip STILL stays ready.
        world.clock.advance(timedelta(minutes=2))
        loop.post_stage(world.conn, world.cfg)
        assert len(ig_calls) == 3, f"ig1 was not retried after {wait_min}m wait elapsed: {ig_calls}"
        assert world.rows("SELECT status FROM clips WHERE id=?", (ig_cid,)) == [("ready",)]
        assert int(db.kv_get(world.conn, f"post_attempts:{ig_cid}:ig1") or "0") == 0

        # 4th refusal (past normal max-attempts): clip STILL keeps its try and stays ready.
        world.clock.advance(timedelta(minutes=wait_min + 1))
        loop.post_stage(world.conn, world.cfg)
        assert len(ig_calls) == 4
        assert world.rows("SELECT status FROM clips WHERE id=?", (ig_cid,)) == [("ready",)]

        # Once identity stops refusing and wait passes, ig1 posts its ready clip cleanly.
        refuse_ig["enabled"] = False
        world.clock.advance(timedelta(minutes=wait_min + 1))
        loop.post_stage(world.conn, world.cfg)
        assert len(world.live(ig_cid)) == 1
        assert world.rows("SELECT status FROM clips WHERE id=?", (ig_cid,)) == [("posted",)]
    finally:
        world.conn.close()
