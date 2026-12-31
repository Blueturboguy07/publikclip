"""Tests for UC10: hold and release of waiting unpaid clips (docs/INVARIANTS.md).

Written strictly from the UC10 specification and existing test helpers, without reading
production source files. Exercises the real user-facing commands (`clip-hold`,
`clip-release`, `app clip-set --action hold|approve|drop`, `app status`) and real
posting stages (`unpaidkit.World` with fake upload site and marketplace desk).
"""
from __future__ import annotations

import itertools
import json
import tempfile
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from autoclip import cli, db
from unpaidkit import World, account, posted_as_stored

MIXES = [
    pytest.param("cli", "cli", id="cli_hold-cli_release"),
    pytest.param("cli", "app", id="cli_hold-app_approve"),
    pytest.param("app", "cli", id="app_hold-cli_release"),
    pytest.param("app", "app", id="app_hold-app_approve"),
]

_PROP_SEQ = itertools.count(1)


# ---------------------------------------------------------------------------
# User-facing command helpers
# ---------------------------------------------------------------------------
def run_cli(capsys, *argv: str) -> tuple[int, str, str]:
    """Run `autoclip.cli.main(list(argv))` and return (exit_code, stdout, combined)."""
    capsys.readouterr()
    try:
        code = cli.main(list(argv))
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    if code is None:
        code = 0
    captured = capsys.readouterr()
    return code, captured.out, captured.out + captured.err


def run_app(capsys, *argv: str) -> dict[str, Any]:
    """Run `autoclip app <argv>` and parse its single JSON response line."""
    code, stdout, combined = run_cli(capsys, "app", *argv)
    assert code == 0, f"app {argv} exited {code}: {combined!r}"
    lines = [ln for ln in stdout.splitlines() if ln.strip()]
    assert len(lines) == 1, f"expected one JSON line for app {argv}, got: {stdout!r}"
    return json.loads(lines[0])


def hold_clip(capsys, via: str, clip_id: str, reason: str = "review hook") -> tuple[bool, Any]:
    """Hold a clip through either the CLI (`clip-hold`) or app bridge (`app clip-set`)."""
    if via == "cli":
        code, _out, text = run_cli(capsys, "clip-hold", clip_id, "--reason", reason)
        return code == 0, text
    if via == "app":
        res = run_app(capsys, "clip-set", "--id", clip_id, "--action", "hold")
        return bool(res.get("ok")), res
    raise ValueError(f"unknown channel: {via}")


def release_clip(capsys, via: str, clip_id: str) -> tuple[bool, Any]:
    """Release a clip through either the CLI (`clip-release`) or app bridge (`app clip-set`)."""
    if via == "cli":
        code, _out, text = run_cli(capsys, "clip-release", clip_id)
        return code == 0, text
    if via == "app":
        res = run_app(capsys, "clip-set", "--id", clip_id, "--action", "approve")
        return bool(res.get("ok")), res
    raise ValueError(f"unknown channel: {via}")


def drop_clip(capsys, clip_id: str) -> dict[str, Any]:
    """Drop a clip through `app clip-set --action drop`."""
    return run_app(capsys, "clip-set", "--id", clip_id, "--action", "drop")


def stored_clips_by_id(capsys) -> dict[str, dict[str, Any]]:
    """Read status page data (`desk.stored_clips`) via `autoclip app status`."""
    res = run_app(capsys, "status")
    assert res.get("ok") is True, f"app status failed: {res!r}"
    desk = res.get("desk")
    assert isinstance(desk, dict), f"missing desk in app status: {res!r}"
    rows = desk.get("stored_clips")
    assert isinstance(rows, list), f"missing desk.stored_clips in app status: {res!r}"
    return {str(row["clip_id"]): row for row in rows}


def clip_status(world: World, clip_id: str) -> str | None:
    rows = world.rows("SELECT status FROM clips WHERE id=?", (clip_id,))
    return rows[0][0] if rows else None


def clip_row_snapshot(world: World, clip_id: str) -> tuple[Any, ...]:
    rows = world.rows(
        "SELECT campaign_id, source_sha256, path, json, score, status FROM clips WHERE id=?",
        (clip_id,),
    )
    assert len(rows) == 1, f"expected one clip row for {clip_id}, got {rows!r}"
    return rows[0]


def stored_summary(entry: dict[str, Any], *, include_account: bool = True) -> tuple[Any, ...]:
    # AD15: for paid clips, stored_clips[].account reflects post_plan and may shift when another clip is held;
    # for unpaid clips, account is fixed to the clip's own account (UC2).
    if include_account:
        return (
            entry.get("state"),
            entry.get("why"),
            entry.get("why_code"),
            entry.get("account"),
            entry.get("platform"),
        )
    return (
        entry.get("state"),
        entry.get("why"),
        entry.get("why_code"),
        entry.get("platform"),
    )


def assert_waiting_not_blocked(entry: dict[str, Any] | None, clip_id: str) -> None:
    """In app status data (`stored_clips`), a waiting clip has state 'ready' and no block reason."""
    assert entry is not None, f"clip {clip_id} missing from desk.stored_clips"
    assert entry.get("state") != "blocked", f"clip {clip_id} wrongly shown as blocked: {entry!r}"
    assert entry.get("state") == "ready", f"clip {clip_id} not shown as waiting ('ready'): {entry!r}"
    assert entry.get("why") is None, f"waiting clip {clip_id} has unexpected why: {entry!r}"
    assert entry.get("why_code") is None, f"waiting clip {clip_id} has unexpected why_code: {entry!r}"


# ---------------------------------------------------------------------------
# 1. Unpaid clips: all four mixes of hold and release
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("hold_via", "release_via"), MIXES)
def test_unpaid_hold_and_release_all_four_mixes(
    make_env, monkeypatch, tmp_path: Path, capsys, hold_via: str, release_via: str
):
    w = World(make_env, monkeypatch, tmp_path)
    try:
        cid = f"unpaid_{hold_via}_{release_via}_01"
        made = w.add_unpaid(cid, "ig1")

        # Starts waiting as unpaid and listed as waiting (not blocked) in stored_clips.
        assert clip_status(w, cid) == "unpaid"
        before_entry = stored_clips_by_id(capsys).get(cid)
        assert_waiting_not_blocked(before_entry, cid)
        assert before_entry["account"] == "ig1"

        # Hold via CLI or app.
        ok_hold, hold_out = hold_clip(capsys, hold_via, cid, reason="check opening")
        assert ok_hold is True, f"hold via {hold_via} failed: {hold_out!r}"
        assert clip_status(w, cid) == "excluded"
        assert db.kv_get(w.conn, f"clip_hold:{cid}") is not None

        held_entry = stored_clips_by_id(capsys).get(cid)
        assert held_entry is not None, f"held unpaid clip {cid} missing from stored_clips"
        assert held_entry.get("state") == "held", f"expected state='held', got {held_entry!r}"

        # While held, real posting passes do not attempt or post the clip.
        w.run(hours=48, step_min=30)
        assert w.tries(cid) == [], f"held unpaid clip {cid} was attempted: {w.tries(cid)!r}"
        assert w.live(cid) == [], f"held unpaid clip {cid} went live: {w.live(cid)!r}"
        assert w.post_ids(cid) == []

        # Release via CLI or app.
        ok_rel, rel_out = release_clip(capsys, release_via, cid)
        assert ok_rel is True, f"release via {release_via} failed: {rel_out!r}"
        assert clip_status(w, cid) == "unpaid", (
            f"UC10: released unpaid clip must return to status 'unpaid', got {clip_status(w, cid)!r}"
        )
        assert db.kv_get(w.conn, f"clip_hold:{cid}") is None

        # Before posting, app status stored_clips shows it waiting, not blocked.
        after_entry = stored_clips_by_id(capsys).get(cid)
        assert_waiting_not_blocked(after_entry, cid)
        assert stored_summary(after_entry) == stored_summary(before_entry), (
            f"stored_clips changed after hold+release: before={before_entry!r}, after={after_entry!r}"
        )

        # After release, a real posting pass posts it once, on its own account only, word for word.
        w.run(hours=48, step_min=30)
        live = w.live(cid)
        assert len(live) == 1, f"expected 1 live post after release, got {live!r}"
        assert live[0]["account"] == "ig1", f"posted on wrong account: {live[0]!r}"
        assert all(a["account"] == "ig1" for a in w.tries(cid)), (
            f"unpaid clip tried on another account: {w.tries(cid)!r}"
        )
        assert posted_as_stored(made, live[0]) is None, posted_as_stored(made, live[0])
        assert w.desk.calls == [], f"unpaid clip must never be submitted to a marketplace: {w.desk.calls!r}"
        assert clip_status(w, cid) == "posted"

        # Further passes never post it a second time.
        w.run(hours=24, step_min=60)
        assert len(w.live(cid)) == 1
    finally:
        w.conn.close()


@pytest.mark.parametrize(("hold_via", "release_via"), [("cli", "app"), ("app", "cli")])
def test_unpaid_before_paid_on_youtube_keeps_priority_after_hold_and_release(
    make_env, monkeypatch, tmp_path: Path, capsys, hold_via: str, release_via: str
):
    """A released before_paid unpaid clip on YouTube waits with its original priority ahead of paid clips."""
    w = World(make_env, monkeypatch, tmp_path)
    try:
        cid = f"unpaid_yt_bp_{hold_via}_{release_via}"
        made = w.add_unpaid(cid, "yt1", before_paid=True)

        ok_hold, hold_out = hold_clip(capsys, hold_via, cid, reason="verify licence")
        assert ok_hold is True, hold_out

        # While held, yt1 does not post it.
        w.run(hours=24, step_min=30)
        assert w.live(cid) == []

        ok_rel, rel_out = release_clip(capsys, release_via, cid)
        assert ok_rel is True, rel_out
        assert clip_status(w, cid) == "unpaid"

        entry = stored_clips_by_id(capsys).get(cid)
        assert_waiting_not_blocked(entry, cid)
        assert entry["account"] == "yt1"

        # Add a high-score paid YouTube clip after release; before_paid unpaid must still post first on yt1.
        paid_id = w.add_paid("yt_competing", platform="youtube", score=99.0)
        w.run(hours=72, step_min=30)

        yt_order = w.order("yt1")
        assert cid in yt_order, f"released YouTube unpaid clip did not post: {yt_order!r}"
        assert yt_order[0] == cid, f"before_paid unpaid clip lost priority over paid clip {paid_id}: {yt_order!r}"
        assert len(w.live(cid)) == 1
        assert posted_as_stored(made, w.live(cid)[0]) is None
    finally:
        w.conn.close()


# ---------------------------------------------------------------------------
# 2. Paid clips: all four mixes of hold and release go back to ready and post
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(("hold_via", "release_via"), MIXES)
def test_paid_hold_and_release_all_four_mixes(
    make_env, monkeypatch, tmp_path: Path, capsys, hold_via: str, release_via: str
):
    w = World(make_env, monkeypatch, tmp_path)
    try:
        cid = w.add_paid(f"paid_{hold_via}_{release_via}", platform="instagram", score=88.0)

        assert clip_status(w, cid) == "ready"
        before_entry = stored_clips_by_id(capsys).get(cid)
        assert_waiting_not_blocked(before_entry, cid)

        ok_hold, hold_out = hold_clip(capsys, hold_via, cid, reason="check audio")
        assert ok_hold is True, f"paid hold via {hold_via} failed: {hold_out!r}"
        assert clip_status(w, cid) == "excluded"
        assert db.kv_get(w.conn, f"clip_hold:{cid}") is not None

        held_entry = stored_clips_by_id(capsys).get(cid)
        assert held_entry is not None and held_entry.get("state") == "held", held_entry

        # While held, posting passes do not touch the paid clip.
        w.run(hours=48, step_min=30)
        assert w.tries(cid) == []
        assert w.live(cid) == []

        # Release returns paid clip to status 'ready', never 'unpaid'.
        ok_rel, rel_out = release_clip(capsys, release_via, cid)
        assert ok_rel is True, f"paid release via {release_via} failed: {rel_out!r}"
        assert clip_status(w, cid) == "ready", (
            f"UC10: released paid clip must return to status 'ready', got {clip_status(w, cid)!r}"
        )
        assert db.kv_get(w.conn, f"clip_hold:{cid}") is None

        after_entry = stored_clips_by_id(capsys).get(cid)
        assert_waiting_not_blocked(after_entry, cid)

        # Real posting pass posts and submits the paid clip once.
        w.run(hours=48, step_min=30)
        assert len(w.live(cid)) == 1
        assert clip_status(w, cid) == "posted"
        assert len(w.desk.calls) == 1
    finally:
        w.conn.close()


# ---------------------------------------------------------------------------
# 3. Dropped or posted unpaid clips cannot be brought back by release
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("was_held_first", [False, True], ids=["dropped_directly", "held_then_dropped"])
@pytest.mark.parametrize("release_via", ["cli", "app"], ids=["cli_release", "app_approve"])
def test_dropped_unpaid_clip_cannot_be_released(
    make_env, monkeypatch, tmp_path: Path, capsys, was_held_first: bool, release_via: str
):
    w = World(make_env, monkeypatch, tmp_path)
    try:
        cid = f"unpaid_drop_{int(was_held_first)}_{release_via}"
        w.add_unpaid(cid, "ig1")

        if was_held_first:
            ok_hold, hold_out = hold_clip(capsys, "cli", cid, reason="inspect first")
            assert ok_hold is True, hold_out

        dropped = drop_clip(capsys, cid)
        assert dropped.get("ok") is True, f"drop failed: {dropped!r}"
        assert clip_status(w, cid) == "excluded"
        assert db.kv_get(w.conn, f"clip_hold:{cid}") is None

        row_before = clip_row_snapshot(w, cid)
        ok_rel, rel_out = release_clip(capsys, release_via, cid)
        assert ok_rel is False, f"release via {release_via} wrongly revived dropped unpaid clip: {rel_out!r}"
        assert clip_status(w, cid) == "excluded"
        assert clip_row_snapshot(w, cid) == row_before

        # Real posting passes must not post the dropped clip.
        w.run(hours=48, step_min=30)
        assert w.tries(cid) == []
        assert w.live(cid) == []
    finally:
        w.conn.close()


@pytest.mark.parametrize("release_via", ["cli", "app"], ids=["cli_release", "app_approve"])
def test_posted_unpaid_clip_cannot_be_released_or_held(
    make_env, monkeypatch, tmp_path: Path, capsys, release_via: str
):
    w = World(make_env, monkeypatch, tmp_path)
    try:
        cid = f"unpaid_posted_{release_via}"
        w.add_unpaid(cid, "ig1")

        w.run(hours=48, step_min=30)
        assert len(w.live(cid)) == 1
        assert clip_status(w, cid) == "posted"

        row_before = clip_row_snapshot(w, cid)

        # Neither release channel may bring a posted unpaid clip back.
        ok_rel, rel_out = release_clip(capsys, release_via, cid)
        assert ok_rel is False, f"release via {release_via} wrongly accepted posted unpaid clip: {rel_out!r}"
        assert clip_status(w, cid) == "posted"
        assert clip_row_snapshot(w, cid) == row_before

        # Holding a posted unpaid clip is also refused on both channels.
        for hold_via in ("cli", "app"):
            ok_hold, hold_out = hold_clip(capsys, hold_via, cid, reason="too late")
            assert ok_hold is False, f"hold via {hold_via} wrongly accepted posted unpaid clip: {hold_out!r}"
            assert clip_status(w, cid) == "posted"
            assert db.kv_get(w.conn, f"clip_hold:{cid}") is None

        # Further posting passes never post it again.
        w.run(hours=48, step_min=30)
        assert len(w.live(cid)) == 1
    finally:
        w.conn.close()


# ---------------------------------------------------------------------------
# 4. Hypothesis property test (fixed seed)
# ---------------------------------------------------------------------------
_UNPAID_SPECS = st.lists(
    st.tuples(st.sampled_from(["ig1", "ig2", "yt1"]), st.booleans()),
    min_size=1,
    max_size=3,
)
_PAID_SPECS = st.lists(
    st.sampled_from(["instagram", "youtube"]),
    min_size=1,
    max_size=2,
)
_OPS = st.lists(
    st.tuples(
        st.integers(min_value=0, max_value=19),
        st.sampled_from(["hold", "release"]),
        st.sampled_from(["cli", "app"]),
    ),
    min_size=1,
    max_size=10,
)


@seed(20261229)
@settings(
    max_examples=25,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(unpaid_specs=_UNPAID_SPECS, paid_specs=_PAID_SPECS, ops=_OPS)
def test_uc10_property_hold_release_sequence_preserves_unheld_clips(
    make_env, monkeypatch, capsys, unpaid_specs, paid_specs, ops
):
    """Any sequence of CLI/app hold and release on paid + unpaid clips leaves every unheld clip exactly as it started."""
    seq = next(_PROP_SEQ)
    with tempfile.TemporaryDirectory(prefix=f"uc10-prop-{seq}-") as root:
        root_path = Path(root)
        accounts = [
            account("ig1", "instagram"),
            account("ig2", "instagram"),
            account("yt1", "youtube"),
        ]
        w = World(make_env, monkeypatch, root_path, accounts=accounts, name=f"uc10p{seq}")
        try:
            clip_ids: list[str] = []
            kinds: dict[str, str] = {}
            unpaid_made: dict[str, Any] = {}

            for i, (acct, bp) in enumerate(unpaid_specs):
                cid = f"prop_u_{seq}_{i}"
                unpaid_made[cid] = w.add_unpaid(cid, acct, before_paid=bp)
                clip_ids.append(cid)
                kinds[cid] = "unpaid"

            for j, plat in enumerate(paid_specs):
                cid = w.add_paid(f"prop_p_{seq}_{j}", platform=plat, score=75.0 + j)
                clip_ids.append(cid)
                kinds[cid] = "paid"

            # Record exact starting state for every clip before any hold/release command.
            initial_rows = {cid: clip_row_snapshot(w, cid) for cid in clip_ids}
            initial_unpaid_kv = {cid: db.kv_get(w.conn, f"unpaid_clip:{cid}") for cid in clip_ids}
            initial_stored_map = stored_clips_by_id(capsys)
            initial_stored = {}
            for cid in clip_ids:
                entry = initial_stored_map.get(cid)
                assert_waiting_not_blocked(entry, cid)
                initial_stored[cid] = stored_summary(entry, include_account=(kinds[cid] == "unpaid"))
                expected_status = "unpaid" if kinds[cid] == "unpaid" else "ready"
                assert clip_status(w, cid) == expected_status

            held_model = {cid: False for cid in clip_ids}

            for raw_idx, action, via in ops:
                cid = clip_ids[raw_idx % len(clip_ids)]
                if action == "hold":
                    was_held = held_model[cid]
                    ok, detail = hold_clip(capsys, via, cid, reason=f"seq-{seq}")
                    if not was_held:
                        assert ok is True, f"hold on waiting {kinds[cid]} {cid} via {via} failed: {detail!r}"
                        held_model[cid] = True
                    else:
                        # Second hold via CLI must refuse; regardless of channel, clip remains held.
                        if via == "cli":
                            assert ok is False, f"CLI clip-hold must refuse already-held {cid}: {detail!r}"
                        assert clip_status(w, cid) == "excluded"
                        assert db.kv_get(w.conn, f"clip_hold:{cid}") is not None
                else:
                    was_held = held_model[cid]
                    ok, detail = release_clip(capsys, via, cid)
                    if was_held:
                        assert ok is True, f"release on held {kinds[cid]} {cid} via {via} failed: {detail!r}"
                        held_model[cid] = False
                    else:
                        # Release on an unheld clip must refuse on CLI and must never change its status.
                        if via == "cli":
                            assert ok is False, f"CLI clip-release must refuse unheld {cid}: {detail!r}"
                        expected_status = "unpaid" if kinds[cid] == "unpaid" else "ready"
                        assert clip_status(w, cid) == expected_status, (
                            f"release on unheld {kinds[cid]} {cid} via {via} corrupted status to "
                            f"{clip_status(w, cid)!r}"
                        )
                        assert db.kv_get(w.conn, f"clip_hold:{cid}") is None

            # Final state check before posting: every unheld clip is identical to how it started.
            final_stored_map = stored_clips_by_id(capsys)
            for cid in clip_ids:
                entry = final_stored_map.get(cid)
                if held_model[cid]:
                    assert clip_status(w, cid) == "excluded", f"held {cid} status={clip_status(w, cid)!r}"
                    assert db.kv_get(w.conn, f"clip_hold:{cid}") is not None
                    assert entry is not None and entry.get("state") == "held", entry
                else:
                    assert clip_row_snapshot(w, cid) == initial_rows[cid], (
                        f"unheld {kinds[cid]} clip {cid} row changed: "
                        f"before={initial_rows[cid]!r}, after={clip_row_snapshot(w, cid)!r}"
                    )
                    assert db.kv_get(w.conn, f"clip_hold:{cid}") is None
                    assert db.kv_get(w.conn, f"unpaid_clip:{cid}") == initial_unpaid_kv[cid]
                    assert_waiting_not_blocked(entry, cid)
                    cur_summary = stored_summary(entry, include_account=(kinds[cid] == "unpaid"))
                    assert cur_summary == initial_stored[cid], (
                        f"unheld {kinds[cid]} clip {cid} stored_clips changed: "
                        f"before={initial_stored[cid]!r}, after={cur_summary!r}"
                    )

            # Behavioral check: run real posting passes. Held clips never post; unheld clips post properly.
            w.run(hours=120, step_min=60)
            for cid in clip_ids:
                if held_model[cid]:
                    assert w.tries(cid) == [], f"held {cid} was attempted during posting"
                    assert w.live(cid) == [], f"held {cid} went live during posting"
                else:
                    live = w.live(cid)
                    assert len(live) == 1, f"unheld {kinds[cid]} {cid} live count={len(live)}: {live!r}"
                    if kinds[cid] == "unpaid":
                        made = unpaid_made[cid]
                        assert live[0]["account"] == made.account, (
                            f"unpaid {cid} posted on {live[0]['account']!r}, expected {made.account!r}"
                        )
                        assert posted_as_stored(made, live[0]) is None
                        for pid in w.post_ids(cid):
                            assert not any(c["post_id"] == pid for c in w.desk.calls), (
                                f"unpaid {cid} post {pid} was submitted to marketplace"
                            )
        finally:
            w.conn.close()
