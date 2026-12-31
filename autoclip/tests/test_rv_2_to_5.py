"""Contract tests for RV2, RV3, RV4, and RV5 (including opposite cases and RV5 property test)."""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from ab_editable_kit import make_real_mp4
from abkit import REAL_POPEN, make_opener, make_youtube_page
from autoclip import appbridge, cli, config, db, signin, unpaid
from autoclip.post import browser, captions
from autoclip.submit.sync_cr import normalize_post_key
from unpaidkit import VISIBLE, World, account

_RV5_COUNTER = itertools.count(1)
SRC_DIR = Path(__file__).resolve().parents[1] / "src"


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


# ---------------------------------------------------------------------------
# RV2: Same reel, same key (plus opposite cases)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://www.instagram.com/reel/Cx12Ab_34-Z/",
        "https://instagram.com/reels/Cx12Ab_34-Z/?igsh=abc123",
        "https://www.instagram.com/p/Cx12Ab_34-Z",
        "https://www.instagram.com/tv/Cx12Ab_34-Z/",
        "https://www.instagram.com/chef.rae/reel/Cx12Ab_34-Z/",
        "https://instagram.com/chef.rae/reels/Cx12Ab_34-Z/?utm_source=ig_web",
        "https://www.instagram.com/other_user/p/Cx12Ab_34-Z/",
        "https://www.instagram.com/other_user/tv/Cx12Ab_34-Z",
    ],
)
def test_rv2_instagram_reel_urls_with_or_without_profile_segment_share_key(url: str) -> None:
    assert normalize_post_key("instagram", url) == ("instagram", "Cx12Ab_34-Z")


def test_rv2_opposite_cases_do_not_falsely_match() -> None:
    # Different shortcodes produce different keys.
    k1 = normalize_post_key("instagram", "https://www.instagram.com/reel/AbCd1234/")
    k2 = normalize_post_key("instagram", "https://www.instagram.com/reel/XyZw9876/")
    assert k1 == ("instagram", "AbCd1234")
    assert k2 == ("instagram", "XyZw9876")
    assert k1 != k2

    # Two leading path segments before /reel/id must NOT collapse to ("instagram", id).
    two_seg = normalize_post_key("instagram", "https://www.instagram.com/a/b/reel/Cx12Ab_34-Z/")
    assert two_seg != ("instagram", "Cx12Ab_34-Z")

    # Unsupported path kinds (/stories/, /explore/, plain profile) must NOT match ("instagram", id).
    assert normalize_post_key("instagram", "https://www.instagram.com/stories/chef.rae/Cx12Ab_34-Z/") != (
        "instagram",
        "Cx12Ab_34-Z",
    )
    assert normalize_post_key("instagram", "https://www.instagram.com/explore/tags/Cx12Ab_34-Z/") != (
        "instagram",
        "Cx12Ab_34-Z",
    )
    assert normalize_post_key("instagram", "https://www.instagram.com/chef.rae/") != ("instagram", "chef.rae")

    # A YouTube URL does not collide with an Instagram key.
    assert normalize_post_key("youtube", "https://www.youtube.com/shorts/Cx12Ab_34-Z") == ("youtube", "Cx12Ab_34-Z")


# ---------------------------------------------------------------------------
# RV3: file_lock with real second process and LOCK_WRITE_GRACE_S
# ---------------------------------------------------------------------------


def _spawn_lock_holder(lock_path: Path, ready_file: Path, release_file: Path) -> subprocess.Popen:
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(SRC_DIR)!r})\n"
        "from autoclip.post.browser import file_lock\n"
        f"lock_path = Path({str(lock_path)!r})\n"
        f"ready = Path({str(ready_file)!r})\n"
        f"release = Path({str(release_file)!r})\n"
        "with file_lock(lock_path, wait_seconds=5.0):\n"
        "    ready.write_text('held', encoding='utf-8')\n"
        "    deadline = time.monotonic() + 20.0\n"
        "    while not release.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.05)\n"
    )
    return REAL_POPEN(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_rv3_real_second_process_holding_lock_blocks_parent_until_released(tmp_path: Path) -> None:
    lock_path = tmp_path / "profile.lock"
    ready_file = tmp_path / "ready.flag"
    release_file = tmp_path / "release.flag"

    proc = _spawn_lock_holder(lock_path, ready_file, release_file)
    try:
        deadline = time.monotonic() + 10.0
        while not ready_file.exists() and time.monotonic() < deadline:
            assert proc.poll() is None, f"Child exited early: {proc.communicate()}"
            time.sleep(0.02)
        assert ready_file.exists(), "Child process never signaled that it acquired file_lock"

        # While the live second process holds the lock, parent MUST fail to acquire it.
        with pytest.raises(browser.LockBusy):
            with browser.file_lock(lock_path, wait_seconds=0.35):
                pass

        # Even if the lock file mtime is older than LOCK_WRITE_GRACE_S, a live process still holds it.
        old_ts = time.time() - (float(browser.LOCK_WRITE_GRACE_S) + 60.0)
        os.utime(lock_path, (old_ts, old_ts))
        with pytest.raises(browser.LockBusy):
            with browser.file_lock(lock_path, wait_seconds=0.35):
                pass

        # Release the child process and wait for exit; parent MUST now acquire cleanly.
        release_file.write_text("go", encoding="utf-8")
        proc.wait(timeout=10.0)
        assert proc.returncode == 0

        with browser.file_lock(lock_path, wait_seconds=1.0):
            assert lock_path.exists()
    finally:
        release_file.write_text("go", encoding="utf-8")
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


@pytest.mark.parametrize("raw_content", ["", "{truncated-json", "not json at all"])
def test_rv3_unreadable_owner_record_respects_lock_write_grace_window(tmp_path: Path, raw_content: str) -> None:
    assert float(browser.LOCK_WRITE_GRACE_S) == pytest.approx(5.0)
    lock_path = tmp_path / "grace.lock"
    lock_path.write_text(raw_content, encoding="utf-8")

    # Younger than LOCK_WRITE_GRACE_S: counts as HELD -> raises LockBusy.
    fresh_ts = time.time()
    os.utime(lock_path, (fresh_ts, fresh_ts))
    with pytest.raises(browser.LockBusy):
        with browser.file_lock(lock_path, wait_seconds=0.25):
            pass

    # Older than LOCK_WRITE_GRACE_S: counts as ABANDONED -> reclaimed and acquired cleanly.
    stale_ts = time.time() - (float(browser.LOCK_WRITE_GRACE_S) + 2.0)
    os.utime(lock_path, (stale_ts, stale_ts))
    with browser.file_lock(lock_path, wait_seconds=1.0):
        owner = json.loads(lock_path.read_text(encoding="utf-8"))
        assert owner.get("pid") == os.getpid()


# ---------------------------------------------------------------------------
# RV4: Reconnected account is connected even when page shows only channel id
# ---------------------------------------------------------------------------


def _seed_yt_home(
    home: Path,
    *,
    account_id: str = "yt1",
    handle: str = "chef_rae",
    channel_id: str = "UC" + "r" * 22,
) -> Any:
    home.mkdir(parents=True, exist_ok=True)
    (home / "profiles" / account_id).mkdir(parents=True, exist_ok=True)
    doc = {
        "settings": {"llm": "gemini"},
        "accounts": [
            {
                "id": account_id,
                "platform": "youtube",
                "handle": handle,
                "channel_id": channel_id,
                "niche": "podcasts",
                "profile_dir": f"profiles/{account_id}",
                "active": True,
                "posting": True,
                "active_hours": "00:00-23:59",
                "created_at": "2026-11-01",
            }
        ],
    }
    (home / "accounts.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    cfg = config.load(home)
    conn = db.connect(cfg)
    conn.close()
    return cfg


@pytest.mark.parametrize("target_account_id", ["yt1", None])
def test_rv4_reconnected_youtube_account_is_connected_when_page_shows_only_channel_id(
    tmp_path: Path, monkeypatch, target_account_id: str | None
) -> None:
    home = tmp_path / f"home_rv4_{target_account_id or 'match'}"
    chan_id = "UC" + "r" * 22
    cfg = _seed_yt_home(home, account_id="yt1", handle="chef_rae", channel_id=chan_id)
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))

    started = signin.verb_account_signin_start(
        cfg, platform="youtube", account_id=target_account_id, spawner=lambda _c, _sid: None
    )
    assert started["ok"] is True, started
    sid = str(started["session_id"])

    # Sign-in page shows ONLY the channel_id, with no @handle on the page.
    page = make_youtube_page(channel_id=chan_id, handle=None)
    opener_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    rc = signin.run_signin_worker(
        home,
        sid,
        opener=make_opener(page, calls=opener_calls),
        installer=lambda *_a, **_k: (True, "", ""),
        poll_interval_s=0.05,
        awake_timeout_s=5.0,
    )
    assert rc == 0
    assert opener_calls

    st_res = signin.verb_account_signin_status(cfg, session_id=sid)
    assert st_res["ok"] is True, st_res
    assert st_res["status"] == "connected", st_res

    final_acct = config.load(home).account("yt1")
    assert final_acct is not None
    assert final_acct.profile_dir.is_dir(), f"Expected final profile dir to exist: {final_acct.profile_dir}"
    assert final_acct.profile_dir.resolve() == (home / "profiles" / "yt1").resolve()
    if target_account_id is None:
        staging_dir = Path(opener_calls[0][0][0]).resolve()
        assert staging_dir != final_acct.profile_dir.resolve()
        assert not staging_dir.exists(), f"Staging folder was not moved/cleaned: {staging_dir}"
    assert not list((home / "profiles").glob("_pending_*"))

    # Saved check must name the handle that yt1 keeps, and status must report state == "connected".
    conn = db.connect(cfg)
    try:
        saved_raw = db.kv_get(conn, "appbridge:acct_check:yt1")
        assert saved_raw is not None, "Expected saved account check after sign-in"
        saved = json.loads(saved_raw)
        assert str(saved.get("expected_handle") or "").lstrip("@").lower() == "chef_rae", saved
    finally:
        conn.close()

    status_payload = appbridge.verb_status(config.load(home), procs=lambda: [])
    assert status_payload["ok"] is True, status_payload
    acct_row = next(a for a in status_payload["accounts"] if a["id"] == "yt1")
    assert acct_row["handle"] == "chef_rae", acct_row
    assert acct_row["state"] == "connected", acct_row


def test_rv4_opposite_case_wrong_channel_id_does_not_mark_account_connected(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "home_rv4_wrong"
    cfg = _seed_yt_home(home, account_id="yt1", handle="chef_rae", channel_id="UC" + "r" * 22)
    monkeypatch.setenv("AUTOCLIP_HOME", str(home))

    started = signin.verb_account_signin_start(
        cfg, platform="youtube", account_id="yt1", spawner=lambda _c, _sid: None
    )
    assert started["ok"] is True, started
    sid = str(started["session_id"])

    # Page shows a DIFFERENT channel id and no matching handle.
    page = make_youtube_page(channel_id="UC" + "z" * 22, handle=None)
    signin.run_signin_worker(
        home,
        sid,
        opener=make_opener(page),
        installer=lambda *_a, **_k: (True, "", ""),
        poll_interval_s=0.05,
        awake_timeout_s=5.0,
    )

    st_res = signin.verb_account_signin_status(cfg, session_id=sid)
    assert st_res["ok"] is True, st_res
    assert st_res["status"] != "connected", f"Mismatched channel_id must not connect yt1: {st_res}"

    status_payload = appbridge.verb_status(config.load(home), procs=lambda: [])
    acct_row = next(a for a in status_payload["accounts"] if a["id"] == "yt1")
    assert acct_row["state"] != "connected", acct_row


# ---------------------------------------------------------------------------
# RV5: Queued Studio title validation and unpaid picker consistency
# ---------------------------------------------------------------------------


@pytest.mark.allow_ffmpeg
def test_rv5_valid_and_unusable_studio_titles_opposite_cases(
    make_env, monkeypatch, tmp_path, capsys
) -> None:
    world = World(
        make_env,
        monkeypatch,
        tmp_path,
        [
            account("yt1", "youtube", active_hours="00:00-23:59"),
            account("ig1", "instagram", active_hours="00:00-23:59"),
        ],
        fake_desk=False,
    )
    try:
        video = make_real_mp4(world.dir / "rv5_base.mp4", duration_s=16, pattern="bars_a")
        _write_evidence(video)

        # Unusable explicit titles on YouTube MUST be refused with bad_args and store nothing in DB.
        for bad_title in ("#shorts #cooking", "   #onlytag   ", "\x00\x07\x0b"):
            before_db = _db_snapshot(world.cfg.home / "state.db")
            res = _bridge(
                capsys, "clip-queue", "--file", str(video), "--account", "yt1", "--title", bad_title
            )
            after_db = _db_snapshot(world.cfg.home / "state.db")
            assert res["ok"] is False, (bad_title, res)
            assert res.get("code") == "bad_args", (bad_title, res)
            assert before_db == after_db, f"Refused bad title {bad_title!r} mutated DB"

        # Clean valid title MUST be accepted, stored as typed, produce a YouTube title, and be accepted by unpaid.pick.
        ok_res = _bridge(
            capsys,
            "clip-queue",
            "--file",
            str(video),
            "--account",
            "yt1",
            "--title",
            "  Sharp knife work in 10 seconds  ",
        )
        assert ok_res["ok"] is True, ok_res
        cid = str(ok_res["clip_id"])
        unpaid_rec = json.loads(db.kv_get(world.conn, f"unpaid_clip:{cid}") or "{}")
        stored_cap = str(unpaid_rec["caption"])
        assert captions.build_caption(stored_cap, []) == stored_cap
        assert captions.youtube_title(stored_cap).strip() != ""

        acct = world.cfg.account("yt1")
        assert acct is not None
        picked = unpaid.pick(world.conn, acct, before_paid=False, clip_id=cid)
        assert picked is not None, f"unpaid.pick rejected accepted queued clip {cid}: {unpaid_rec}"
        assert picked[0].id == cid
    finally:
        world.conn.close()


_UGLY_TITLES = st.one_of(
    st.text(
        alphabet=st.characters(
            blacklist_categories=("Cs",),
            min_codepoint=1,
            max_codepoint=0x1F64F,
        ),
        min_size=0,
        max_size=140,
    ),
    st.sampled_from(
        [
            "",
            "   \t\n  ",
            "#one #two #three",
            "Line 1\nLine 2\n#tag1 #tag2 #tag3 #tag4 #tag5",
            "A" * 240,
            "\"Quoted\" <angle> & ampersand -- ... !!!",
            "Title with \x07 bell and \u200b zero width and \u202e rtl",
            "   ---   ...   ###   ",
            "Cafe naive resume 123",
            "http://example.com https://example.org/foo",
            "hello" + (" #tag" * 30),
        ]
    ),
)


@pytest.mark.allow_ffmpeg
@seed(20261228)
@settings(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    platform=st.sampled_from(["youtube", "instagram", "tiktok"]),
    title=_UGLY_TITLES,
)
def test_rv5_property_ugly_titles_refused_cleanly_or_accepted_by_unpaid_picker(
    make_env,
    monkeypatch,
    tmp_path_factory,
    capsys,
    platform: str,
    title: str,
) -> None:
    run_id = next(_RV5_COUNTER)
    tmp_path = tmp_path_factory.mktemp(f"rv5_prop_{run_id}")
    acct_id = f"acc_{platform[:2]}"
    world = World(
        make_env,
        monkeypatch,
        tmp_path,
        [account(acct_id, platform, active_hours="00:00-23:59")],
        name=f"home_{platform}_{run_id}",
        fake_desk=False,
    )
    try:
        video = make_real_mp4(world.dir / "clip.mp4", duration_s=16, pattern="bars_a")
        _write_evidence(video)

        before_db = _db_snapshot(world.cfg.home / "state.db")
        res = _bridge(
            capsys,
            "clip-queue",
            "--file",
            str(video),
            "--account",
            acct_id,
            "--title",
            title,
        )
        after_db = _db_snapshot(world.cfg.home / "state.db")

        if not res["ok"]:
            assert res.get("code") == "bad_args", (platform, title, res)
            assert before_db == after_db, f"Refused title {title!r} mutated DB"
        else:
            cid = str(res["clip_id"])
            unpaid_rec = json.loads(db.kv_get(world.conn, f"unpaid_clip:{cid}") or "{}")
            stored_cap = str(unpaid_rec["caption"])
            assert captions.build_caption(stored_cap, []) == stored_cap, (platform, title, stored_cap)
            if platform == "youtube":
                assert captions.youtube_title(stored_cap).strip() != "", (title, stored_cap)

            acct = world.cfg.account(acct_id)
            assert acct is not None
            picked = unpaid.pick(world.conn, acct, before_paid=False, clip_id=cid)
            assert picked is not None, f"Accepted clip {cid} for {platform} title={title!r} was rejected by unpaid.pick"
            assert picked[0].id == cid
    finally:
        world.conn.close()
