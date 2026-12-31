"""Posting safety rules PS1 (current stop controls) and PS4 (holding an upload).

Written strictly from docs/INVARIANTS.md ("Posting safety", PS1 and PS4) and public
contracts (`loop.tick`, `loop.post_stage`, `loop.recover_orphaned_posting_clips`,
`post.post`, `appbridge.dispatch`, `cli.main`).

Only the outermost browser upload drivers (`instagram.upload_reel`, `youtube.upload_short`,
`tiktok.upload_video`) are replaced so we observe exact publish click counts after every
real bot check, SQLite transaction, and `accounts.yaml` reload has run.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest
import yaml
from hypothesis import HealthCheck, given, seed, settings, strategies as st

from autoclip import appbridge, cli, config, db, loop, post
from autoclip.post import browser, instagram, tiktok, youtube
from autoclip.types import ClipRecord
from abkit import make_instagram_page, make_opener
from conftest import install_accepting_campaign_status, iso, make_campaign
from loopclock import FakeClock
from loopkit import neutralize_stages

UTC = timezone.utc
START = datetime(2026, 12, 24, 15, 0, tzinfo=UTC)
CH_YT1 = "UC" + "a" * 22
CH_YT2 = "UC" + "b" * 22


def _make_accounts(home: Path) -> list[dict[str, Any]]:
    created = iso(START - timedelta(days=15))
    return [
        {
            "id": "ig1",
            "platform": "instagram",
            "niche": "podcasts",
            "handle": "@ig_one",
            "profile_dir": "profiles/ig1",
            "active": True,
            "posting": True,
            "created_at": created,
        },
        {
            "id": "yt1",
            "platform": "youtube",
            "niche": "podcasts",
            "handle": "@yt_one",
            "channel_id": CH_YT1,
            "profile_dir": "profiles/yt1",
            "active": True,
            "posting": True,
            "created_at": created,
        },
        {
            "id": "tt1",
            "platform": "tiktok",
            "niche": "podcasts",
            "handle": "@tt_one",
            "profile_dir": "profiles/tt1",
            "active": True,
            "posting": True,
            "created_at": created,
        },
    ]


class UploadHarness:
    """Outermost fake browser upload driver across Instagram, YouTube, and TikTok."""

    def __init__(self, platform_of: Callable[[str], str]):
        self.platform_of = platform_of
        self.clicks: list[dict[str, Any]] = []
        self.attempts_started: list[dict[str, Any]] = []
        self.before_gate: Callable[[dict[str, Any]], None] | None = None
        self.after_gate: Callable[[dict[str, Any]], None] | None = None
        self._seq = 0

    def _run_upload(
        self,
        page: Any,
        platform: str,
        video_path: Path,
        mark_unknown: Callable[[], None] | None,
    ) -> browser.Outcome:
        ctx_info = {"account": page.account, "platform": platform, "video": Path(video_path)}
        self.attempts_started.append(ctx_info)
        if self.before_gate is not None:
            self.before_gate(ctx_info)
        if mark_unknown is not None:
            mark_unknown()
        if self.after_gate is not None:
            self.after_gate(ctx_info)
        self._seq += 1
        code = f"POST{self._seq:04d}XYZ"
        self.clicks.append({**ctx_info, "code": code})
        if platform == "instagram":
            url = f"https://www.instagram.com/reel/{code}/"
        elif platform == "youtube":
            url = f"https://www.youtube.com/shorts/{code}"
        else:
            url = f"https://www.tiktok.com/@tt_one/video/74000000000000{self._seq:05d}"
            code = f"74000000000000{self._seq:05d}"
        return browser.Outcome(post_id=code, post_url=url, notes=[])

    def install(self, monkeypatch) -> "UploadHarness":
        @contextlib.contextmanager
        def open_profile(profile_dir, **_k):
            acc = Path(profile_dir).name
            page = SimpleNamespace(
                account=acc,
                platform=self.platform_of(acc),
                url="",
                goto=lambda *a, **k: None,
                wait_for_timeout=lambda *_a: None,
            )
            yield SimpleNamespace(), page

        monkeypatch.setattr(browser, "open_profile", open_profile)
        monkeypatch.setattr(browser, "browser_locks", lambda *a, **k: contextlib.nullcontext())
        monkeypatch.setattr(browser, "ensure_clear", lambda *a, **k: None)
        monkeypatch.setattr(
            instagram,
            "upload_reel",
            lambda ctx, page, *, video, mark_unknown, **k: self._run_upload(page, "instagram", video, mark_unknown),
        )
        monkeypatch.setattr(
            youtube,
            "upload_short",
            lambda ctx, page, *, video, mark_unknown, **k: self._run_upload(page, "youtube", video, mark_unknown),
        )
        monkeypatch.setattr(
            tiktok,
            "upload_video",
            lambda ctx, page, *, video_path, mark_unknown=None, **k: self._run_upload(
                page, "tiktok", Path(video_path), mark_unknown
            ),
        )
        monkeypatch.setattr(post, "public_check", lambda *a, **k: True)
        monkeypatch.setattr(post, "public_check_detail", lambda *a, **k: (True, "ok"))
        return self


_ENV_COUNTER = 0


def _build_env(make_env, monkeypatch, *, start: datetime = START):
    global _ENV_COUNTER
    _ENV_COUNTER += 1
    clock = FakeClock(start)
    clock.install(monkeypatch)
    e = make_env(accounts=[], home_name=f"ps1-{_ENV_COUNTER}")
    raw_accounts = _make_accounts(e.home)
    for acct in raw_accounts:
        d = e.home / acct["profile_dir"] / "Default"
        d.mkdir(parents=True, exist_ok=True)
        (d / "Preferences").write_text("{}", encoding="utf-8")
    (e.home / "accounts.yaml").write_text(yaml.safe_dump({"accounts": raw_accounts}, sort_keys=False), encoding="utf-8")
    e.cfg = config.load(e.home)
    e.conn.close()
    e.conn = db.connect(e.cfg)

    camp = make_campaign(
        id="cr-ps1",
        title="Safety Podcast",
        platforms=["instagram", "youtube", "tiktok"],
        cpm_by_platform={"instagram": 3.0, "youtube": 3.0, "tiktok": 3.0},
        ends_at="2030-06-30T00:00:00+00:00",
        required_tags=[],
        required_mentions=[],
    )
    db.save_campaign(e.conn, camp, status="joined")
    install_accepting_campaign_status(monkeypatch)
    neutralize_stages(monkeypatch)
    monkeypatch.setattr(loop, "_research_wanted", lambda *a, **k: False)

    plat_map = {a["id"]: a["platform"] for a in raw_accounts}
    harness = UploadHarness(lambda aid: plat_map.get(aid, "instagram")).install(monkeypatch)
    return e, clock, harness, camp


def _seed_clip(
    e,
    cid: str,
    *,
    platform: str = "instagram",
    campaign_id: str = "cr-ps1",
    status: str = "ready",
    score: float = 88.0,
) -> Path:
    clip_path = e.home / "clips" / campaign_id / f"{cid}.mp4"
    clip_path.parent.mkdir(parents=True, exist_ok=True)
    clip_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + cid.encode("utf-8") * 40)
    digest = hashlib.sha256(clip_path.read_bytes()).hexdigest()
    clip_path.with_suffix(".evidence.json").write_text(
        json.dumps({
            "clip_sha256": digest,
            "layers": [{"type": "card", "start_s": 3.0, "end_s": 7.0, "text": "Context", "adds_info": True}],
        }),
        encoding="utf-8",
    )
    rec = ClipRecord(
        id=cid,
        campaign_id=campaign_id,
        source_sha256=f"src-{cid}",
        path=str(clip_path),
        duration_s=24.0,
        score=score,
        best_platform=platform,
        originality=["card"],
        caption_preset="clean",
        card_style="dark",
        phash=digest[:16],
        caption_text=f"Clip {cid} story #ad",
        hashtags=["#ad", "#podcast"],
        title=f"Story about {cid}",
    )
    db.save_clip(e.conn, rec, status=status)
    return clip_path


def _edit_accounts_yaml(home: Path, mutate: Callable[[list[dict[str, Any]]], None]) -> None:
    p = home / "accounts.yaml"
    doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    mutate(doc["accounts"])
    p.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _set_wrong_account(cfg: config.Config, account_id: str, seen: str, now: datetime) -> None:
    res = appbridge.verb_account_check(
        cfg,
        account_id=account_id,
        opener=make_opener(make_instagram_page(handle=seen)),
        now=now,
    )
    assert res["ok"] is True and res["state"] == "wrong_account", res


def _retry_count(conn, cid: str) -> int:
    rows = conn.execute(
        "SELECT key, value FROM kv WHERE key LIKE ?",
        (f"%{cid}%",),
    ).fetchall()
    total = 0
    for k, v in rows:
        if "retry" in str(k).lower():
            try:
                total += int(v)
            except (TypeError, ValueError):
                pass
    return total


# ---------------------------------------------------------------------------
# PS1: loop.tick live reload of accounts.yaml
# ---------------------------------------------------------------------------


def test_ps1_loop_tick_rereads_accounts_yaml_at_start_of_every_tick(make_env, monkeypatch):
    e, clock, harness, _ = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-reload", platform="instagram")

    # Hold a stale cfg loaded while posting=True, then turn posting=False on disk.
    stale_cfg = config.load(e.home)
    _edit_accounts_yaml(e.home, lambda accts: [a.update(posting=False) for a in accts if a["id"] == "ig1"])

    st_obj = loop.State()
    try:
        loop.tick(e.conn, stale_cfg, st_obj, now=clock.now())
        assert harness.clicks == [], "loop.tick used stale accounts.yaml and posted after posting=false"
        assert e.conn.execute("SELECT status FROM clips WHERE id='c-reload'").fetchone()[0] == "ready"

        # Re-enable posting=True on disk while still passing the original stale_cfg -> next tick posts.
        _edit_accounts_yaml(e.home, lambda accts: [a.update(posting=True) for a in accts if a["id"] == "ig1"])
        clock.advance(timedelta(minutes=5))
        loop.tick(e.conn, stale_cfg, st_obj, now=clock.now())
        assert len(harness.clicks) == 1
        assert harness.clicks[0]["account"] == "ig1"
    finally:
        st_obj.pool.shutdown(wait=True)
        st_obj.research_pool.shutdown(wait=True)


def test_ps1_normal_valid_controls_click_once_and_publish(make_env, monkeypatch):
    e, clock, harness, _ = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-ok-ig", platform="instagram")
    _seed_clip(e, "c-ok-yt", platform="youtube")
    _seed_clip(e, "c-ok-tt", platform="tiktok")

    out = []
    for aid, cid in (("ig1", "c-ok-ig"), ("yt1", "c-ok-yt"), ("tt1", "c-ok-tt")):
        clock.advance(timedelta(minutes=30))
        out.extend(loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id=aid, clip_id=cid))
    assert len(harness.clicks) == 3
    assert {c["platform"] for c in harness.clicks} == {"instagram", "youtube", "tiktok"}
    statuses = dict(e.conn.execute("SELECT clip_id, status FROM posts").fetchall())
    assert statuses == {"c-ok-ig": "published", "c-ok-yt": "published", "c-ok-tt": "published"}
    assert out


# ---------------------------------------------------------------------------
# PS1: Click-gate stops mid-upload across every required condition
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stop_kind,platform,account_id",
    [
        ("pause_file", "instagram", "ig1"),
        ("pause_file_odd_text", "youtube", "yt1"),
        ("pause_file", "tiktok", "tt1"),
        ("account_removed", "instagram", "ig1"),
        ("active_false", "instagram", "ig1"),
        ("posting_false", "youtube", "yt1"),
        ("posting_false", "tiktok", "tt1"),
        ("platform_changed", "instagram", "ig1"),
        ("profile_changed", "instagram", "ig1"),
        ("handle_changed", "instagram", "ig1"),
        ("channel_id_changed", "youtube", "yt1"),
        ("account_blocked", "instagram", "ig1"),
        ("wrong_account_check", "instagram", "ig1"),
        ("clip_hold", "youtube", "yt1"),
    ],
)
def test_ps1_click_gate_stops_mid_upload_with_zero_clicks_and_no_retry(
    make_env, monkeypatch, stop_kind, platform, account_id
):
    e, clock, harness, _ = _build_env(make_env, monkeypatch)
    cid = f"c-{stop_kind}-{platform}"
    _seed_clip(e, cid, platform=platform)

    def trip_stop(_info):
        if stop_kind == "pause_file":
            (e.home / "PAUSE").write_text("owner pressed pause", encoding="utf-8")
        elif stop_kind == "pause_file_odd_text":
            (e.home / "PAUSE").write_text(
                'Owner says "stop now!" \U0001f6d1 ' + ("x" * 2000), encoding="utf-8"
            )
        elif stop_kind == "account_removed":
            _edit_accounts_yaml(e.home, lambda accts: [accts.remove(a) for a in list(accts) if a["id"] == account_id])
        elif stop_kind == "active_false":
            _edit_accounts_yaml(e.home, lambda accts: [a.update(active=False) for a in accts if a["id"] == account_id])
        elif stop_kind == "posting_false":
            _edit_accounts_yaml(e.home, lambda accts: [a.update(posting=False) for a in accts if a["id"] == account_id])
        elif stop_kind == "platform_changed":
            _edit_accounts_yaml(
                e.home, lambda accts: [a.update(platform="youtube") for a in accts if a["id"] == account_id]
            )
        elif stop_kind == "profile_changed":
            _edit_accounts_yaml(
                e.home, lambda accts: [a.update(profile_dir="profiles/other_dir") for a in accts if a["id"] == account_id]
            )
        elif stop_kind == "handle_changed":
            _edit_accounts_yaml(
                e.home, lambda accts: [a.update(handle="@someone_else") for a in accts if a["id"] == account_id]
            )
        elif stop_kind == "channel_id_changed":
            _edit_accounts_yaml(
                e.home, lambda accts: [a.update(channel_id=CH_YT2) for a in accts if a["id"] == account_id]
            )
        elif stop_kind in ("account_blocked", "wrong_account_check", "clip_hold"):
            c2 = db.connect(e.cfg)
            try:
                if stop_kind == "account_blocked":
                    db.record_event(c2, account_id, "captcha", "verify account", ts=clock.now())
                elif stop_kind == "wrong_account_check":
                    _set_wrong_account(config.load(e.home), account_id, "intruder", clock.now())
                    assert db.account_wrong_account(c2, account_id) is True
                else:
                    db.kv_set(c2, f"clip_hold:{cid}", json.dumps({"ts": iso(clock.now()), "reason": "owner hold"}))
            finally:
                c2.close()
        else:
            raise AssertionError(stop_kind)

    harness.before_gate = trip_stop
    retries_before = _retry_count(e.conn, cid)
    res = loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id=account_id, clip_id=cid)

    assert len(harness.attempts_started) == 1, "upload should have started before mid-upload stop"
    assert harness.clicks == [], f"PS1 violation: publish click happened despite {stop_kind}"
    assert res, "expected a stage result for the stopped attempt"

    # Check post.post outcome stored in DB: failed_safe with "Posting stopped: ..."
    row = e.conn.execute(
        "SELECT status, error, posted_at FROM posts WHERE clip_id=? ORDER BY id DESC LIMIT 1",
        (cid,),
    ).fetchone()
    assert row is not None
    assert row[0] == "failed_safe", f"expected failed_safe, got {row!r}"
    assert str(row[1] or "").startswith("Posting stopped: "), f"unexpected error text: {row[1]!r}"
    assert not row[2], f"safe click-gate stop must not stamp posted_at: {row!r}"

    # Clip returns to waiting state (or excluded if held per PS4), without charging a retry.
    clip_status = e.conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0]
    expected_clip_status = "excluded" if stop_kind == "clip_hold" else "ready"
    assert clip_status == expected_clip_status, f"expected {expected_clip_status}, got {clip_status}"
    assert _retry_count(e.conn, cid) == retries_before, "PS1: stop control must not charge a retry"


def test_ps1_direct_post_post_returns_failed_safe_with_posting_stopped_prefix(make_env, monkeypatch):
    e, clock, harness, _ = _build_env(make_env, monkeypatch)
    clip_path = _seed_clip(e, "c-direct", platform="instagram")
    k = "c-direct:ig1"
    e.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status) VALUES(?,?,?,?,?)",
        ("c-direct", "ig1", "instagram", k, "pending"),
    )
    e.conn.commit()

    def flip_pause(_info):
        (e.home / "PAUSE").write_text("stop", encoding="utf-8")

    harness.before_gate = flip_pause
    result = post.post(
        e.cfg,
        "instagram",
        "ig1",
        clip_path,
        "Caption #ad",
        ["#ad"],
        None,
        k,
        paid_content=True,
        disclosure="#ad",
    )
    assert harness.clicks == []
    assert result.status == "failed_safe"
    assert str(result.error or "").startswith("Posting stopped: "), result


def test_ps1_pause_and_resume_across_restart_allows_later_publish(make_env, monkeypatch):
    e, clock, harness, _ = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-resume", platform="instagram")

    harness.before_gate = lambda _i: (e.home / "PAUSE").write_text("lunch break", encoding="utf-8")
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-resume")
    assert harness.clicks == []
    assert e.conn.execute("SELECT status FROM clips WHERE id='c-resume'").fetchone()[0] == "ready"

    # Restart (new DB connection, fresh config), clear PAUSE, and post.
    e.conn.close()
    (e.home / "PAUSE").unlink()
    e.cfg = config.load(e.home)
    e.conn = db.connect(e.cfg)
    harness.before_gate = None
    clock.advance(timedelta(minutes=5))
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id="c-resume")
    assert len(harness.clicks) == 1
    assert e.conn.execute("SELECT status FROM clips WHERE id='c-resume'").fetchone()[0] == "posted"


def test_ps1_one_stopped_account_does_not_block_other_accounts(make_env, monkeypatch):
    e, clock, harness, _ = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-ig-off", platform="instagram")
    _seed_clip(e, "c-yt-on", platform="youtube")
    _edit_accounts_yaml(e.home, lambda accts: [a.update(posting=False) for a in accts if a["id"] == "ig1"])

    st_obj = loop.State()
    try:
        loop.tick(e.conn, e.cfg, st_obj, now=clock.now())
    finally:
        st_obj.pool.shutdown(wait=True)
        st_obj.research_pool.shutdown(wait=True)
    assert [c["account"] for c in harness.clicks] == ["yt1"]
    assert e.conn.execute("SELECT status FROM clips WHERE id='c-ig-off'").fetchone()[0] == "ready"


@seed(2026122801)
@settings(max_examples=20, deadline=None, database=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    steps=st.lists(
        st.sampled_from(["pause", "unpause", "posting_off", "posting_on", "hold", "unhold", "try_post"]),
        min_size=1,
        max_size=12,
    )
)
def test_ps1_stop_controls_state_machine(make_env, monkeypatch, steps):
    with monkeypatch.context() as mp:
        e, clock, harness, _ = _build_env(make_env, mp)
        try:
            _seed_clip(e, "c-sm", platform="instagram")
            paused = False
            posting = True
            held = False
            published = False

            for step in steps:
                if step == "pause":
                    (e.home / "PAUSE").write_text("paused", encoding="utf-8")
                    paused = True
                elif step == "unpause":
                    if (e.home / "PAUSE").exists():
                        (e.home / "PAUSE").unlink()
                    paused = False
                elif step == "posting_off":
                    _edit_accounts_yaml(e.home, lambda accts: [a.update(posting=False) for a in accts if a["id"] == "ig1"])
                    posting = False
                elif step == "posting_on":
                    _edit_accounts_yaml(e.home, lambda accts: [a.update(posting=True) for a in accts if a["id"] == "ig1"])
                    posting = True
                elif step == "hold":
                    if not published:
                        appbridge.dispatch(config.load(e.home), ["clip-set", "--id", "c-sm", "--action", "hold"])
                        held = True
                elif step == "unhold":
                    if not published and held:
                        appbridge.dispatch(config.load(e.home), ["clip-set", "--id", "c-sm", "--action", "approve"])
                        held = False
                elif step == "try_post":
                    before = len(harness.clicks)
                    clock.advance(timedelta(minutes=2))
                    st_obj = loop.State()
                    try:
                        loop.tick(e.conn, e.cfg, st_obj, now=clock.now())
                    finally:
                        st_obj.pool.shutdown(wait=True)
                        st_obj.research_pool.shutdown(wait=True)
                    after = len(harness.clicks)
                    if paused or (not posting) or held or published:
                        assert after == before, f"clicked while stopped: {paused=} {posting=} {held=} {published=}"
                    else:
                        assert after == before + 1
                        published = True
            assert len(harness.clicks) <= 1
        finally:
            e.conn.close()


# ---------------------------------------------------------------------------
# PS4: Holding an upload (clip-set --action hold and autoclip clip-hold)
# ---------------------------------------------------------------------------


def test_ps4_ready_clip_becomes_excluded_immediately_on_hold(make_env, monkeypatch, capsys):
    e, clock, harness, _ = _build_env(make_env, monkeypatch)
    _seed_clip(e, "c-ready-app", platform="instagram")
    _seed_clip(e, "c-ready-cli", platform="youtube")

    r_app = appbridge.dispatch(e.cfg, ["clip-set", "--id", "c-ready-app", "--action", "hold"])
    assert r_app["ok"] is True, r_app
    assert db.kv_get(e.conn, "clip_hold:c-ready-app") is not None
    assert e.conn.execute("SELECT status FROM clips WHERE id='c-ready-app'").fetchone()[0] == "excluded"

    rc = cli.main(["clip-hold", "c-ready-cli", "--reason", 'Hold "clip" now \U0001f914'])
    capsys.readouterr()
    assert rc == 0
    assert db.kv_get(e.conn, "clip_hold:c-ready-cli") is not None
    assert e.conn.execute("SELECT status FROM clips WHERE id='c-ready-cli'").fetchone()[0] == "excluded"

    loop.post_stage(e.conn, e.cfg, now=clock.now())
    assert harness.clicks == []


@pytest.mark.parametrize("via", ["app", "cli"])
def test_ps4_hold_during_pending_upload_before_gate_stops_click_and_excludes_clip(
    make_env, monkeypatch, capsys, via
):
    e, clock, harness, _ = _build_env(make_env, monkeypatch)
    cid = f"c-hold-pre-{via}"
    _seed_clip(e, cid, platform="instagram")
    hold_outcome: dict[str, Any] = {}

    def hold_mid_upload(_info):
        # Verify clip is currently posting and sole live post is pending with no posted_at.
        check_conn = db.connect(e.cfg)
        try:
            assert check_conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0] == "posting"
            rows = check_conn.execute("SELECT status, posted_at FROM posts WHERE clip_id=?", (cid,)).fetchall()
            assert len(rows) == 1 and rows[0][0] == "pending" and not rows[0][1]
        finally:
            check_conn.close()

        if via == "app":
            hold_outcome["res"] = appbridge.dispatch(config.load(e.home), ["clip-set", "--id", cid, "--action", "hold"])
        else:
            rc = cli.main(["clip-hold", cid, "--reason", "stop before share"])
            capsys.readouterr()
            hold_outcome["rc"] = rc

    harness.before_gate = hold_mid_upload
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id=cid)

    if via == "app":
        assert hold_outcome["res"]["ok"] is True, hold_outcome
    else:
        assert hold_outcome["rc"] == 0, hold_outcome

    assert harness.clicks == [], "PS4: Hold before click gate must produce zero publish clicks"
    assert db.kv_get(e.conn, f"clip_hold:{cid}") is not None
    assert e.conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0] == "excluded"


@pytest.mark.parametrize("via", ["app", "cli"])
def test_ps4_hold_after_click_gate_fails_and_preserves_post(make_env, monkeypatch, capsys, via):
    e, clock, harness, _ = _build_env(make_env, monkeypatch)
    cid = f"c-hold-post-{via}"
    _seed_clip(e, cid, platform="instagram")
    hold_outcome: dict[str, Any] = {}

    def hold_after_gate(_info):
        # Gate has already committed unknown + posted_at before the click completes.
        if via == "app":
            hold_outcome["res"] = appbridge.dispatch(config.load(e.home), ["clip-set", "--id", cid, "--action", "hold"])
        else:
            rc = cli.main(["clip-hold", cid, "--reason", "too late"])
            capsys.readouterr()
            hold_outcome["rc"] = rc

    harness.after_gate = hold_after_gate
    loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id=cid)

    if via == "app":
        assert hold_outcome["res"]["ok"] is False, f"PS4: hold after gate must fail, got {hold_outcome}"
    else:
        assert hold_outcome["rc"] != 0, f"PS4: cli clip-hold after gate must fail, got {hold_outcome}"

    assert len(harness.clicks) == 1
    assert db.kv_get(e.conn, f"clip_hold:{cid}") is None, "failed hold must not leave clip_hold kv set"
    post_status = e.conn.execute("SELECT status FROM posts WHERE clip_id=?", (cid,)).fetchone()[0]
    assert post_status == "published"


def test_ps4_hold_while_posting_then_worker_crash_recovers_to_excluded(make_env, monkeypatch):
    e, clock, harness, _ = _build_env(make_env, monkeypatch)
    cid = "c-hold-crash"
    _seed_clip(e, cid, platform="instagram")

    # Simulate an orphaned pre-click posting claim: clips.status='posting', posts.status='pending', posted_at=NULL.
    old_ts = iso(clock.now() - timedelta(hours=2))
    e.conn.execute("UPDATE clips SET status='posting' WHERE id=?", (cid,))
    e.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, posted_at) VALUES(?,?,?,?,?,?)",
        (cid, "ig1", "instagram", f"{cid}:ig1", "pending", None),
    )
    e.conn.execute("UPDATE clips SET created_at=? WHERE id=?", (old_ts, cid))
    e.conn.commit()

    r = appbridge.dispatch(e.cfg, ["clip-set", "--id", cid, "--action", "hold"])
    assert r["ok"] is True, r
    assert db.kv_get(e.conn, f"clip_hold:{cid}") is not None

    # Now orphan recovery runs after the worker is gone: clip MUST become excluded, never ready!
    loop.recover_orphaned_posting_clips(e.conn, e.cfg, now=clock.now() + timedelta(hours=2), min_age_minutes=0)
    assert e.conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0] == "excluded"

    loop.post_stage(e.conn, e.cfg, now=clock.now() + timedelta(hours=2), account_id="ig1")
    assert harness.clicks == []


def test_ps4_concurrent_click_gate_and_hold_serialize_cleanly(make_env, monkeypatch):
    """Two threads race the publish click gate and clip-set --action hold across several rounds."""
    for round_idx in range(6):
        e, clock, harness, _ = _build_env(make_env, monkeypatch)
        try:
            cid = f"c-race-{round_idx}"
            _seed_clip(e, cid, platform="instagram")
            barrier = threading.Barrier(2, timeout=10)
            hold_res: dict[str, Any] = {}

            def sync_before_gate(_info):
                barrier.wait()

            harness.before_gate = sync_before_gate

            def run_upload():
                c = db.connect(e.cfg)
                try:
                    loop.post_stage(c, config.load(e.home), now=clock.now(), account_id="ig1", clip_id=cid)
                finally:
                    c.close()

            def run_hold():
                barrier.wait()
                hold_res["out"] = appbridge.dispatch(
                    config.load(e.home), ["clip-set", "--id", cid, "--action", "hold"]
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(run_upload)
                f2 = pool.submit(run_hold)
                f1.result(timeout=15)
                f2.result(timeout=15)

            held_ok = bool(hold_res["out"].get("ok"))
            clicks = len(harness.clicks)
            clip_status = e.conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0]
            if held_ok:
                assert clicks == 0, f"round {round_idx}: hold succeeded AND publish clicked!"
                assert clip_status == "excluded", f"round {round_idx}: held clip ended {clip_status!r}"
            else:
                assert clicks == 1, f"round {round_idx}: hold failed yet clicks={clicks}"
                assert db.kv_get(e.conn, f"clip_hold:{cid}") is None
        finally:
            e.conn.close()


@seed(2026122804)
@settings(max_examples=15, deadline=None, database=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    timing=st.sampled_from(["before_start", "before_gate", "after_gate"]),
    via=st.sampled_from(["app", "cli"]),
)
def test_ps4_hold_ordering_model(make_env, monkeypatch, capsys, timing, via):
    with monkeypatch.context() as mp:
        e, clock, harness, _ = _build_env(make_env, mp)
        try:
            cid = f"c-ps4-{timing}-{via}"
            _seed_clip(e, cid, platform="instagram")
            hold_ok: list[bool] = []

            def do_hold():
                if via == "app":
                    r = appbridge.dispatch(config.load(e.home), ["clip-set", "--id", cid, "--action", "hold"])
                    hold_ok.append(bool(r.get("ok")))
                else:
                    rc = cli.main(["clip-hold", cid, "--reason", "model"])
                    capsys.readouterr()
                    hold_ok.append(rc == 0)

            if timing == "before_start":
                do_hold()
                assert hold_ok == [True]
                assert e.conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0] == "excluded"
                loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id=cid)
                assert harness.clicks == []
            elif timing == "before_gate":
                harness.before_gate = lambda _i: do_hold()
                loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id=cid)
                assert hold_ok == [True]
                assert harness.clicks == []
                assert e.conn.execute("SELECT status FROM clips WHERE id=?", (cid,)).fetchone()[0] == "excluded"
            else:
                harness.after_gate = lambda _i: do_hold()
                loop.post_stage(e.conn, e.cfg, now=clock.now(), account_id="ig1", clip_id=cid)
                assert hold_ok == [False]
                assert len(harness.clicks) == 1
                assert db.kv_get(e.conn, f"clip_hold:{cid}") is None
        finally:
            e.conn.close()
