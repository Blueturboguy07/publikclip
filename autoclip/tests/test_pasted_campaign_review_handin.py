"""PAC6 and PAC7: human join, the review queue, one publish, and hand-in."""
from contextlib import contextmanager
import csv
import json
import os
import subprocess
import zlib
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import HealthCheck, example, given, seed, settings, strategies as st

from autoclip import appdata, approvals, cli, clip, db, janitor, loop, post, track
from autoclip.post import browser as post_browser, instagram
from autoclip.types import Source
from loopclock import FakeClock
from test_noclip_reasons import EngineRepo, FakeProc, FakePublikclip, install_subprocess_router
from test_pasted_campaign_intake import (
    RULES, URL, WATCH, add_args, app, campaign_id, isolated, pasted_campaign_test_home, refused,
)
from test_pasted_campaign_provenance_liveness import NOW, public_footage_metadata

USES_MEMBER_RULES = True
SCRIPTS_CAMPAIGN_STATUS = True

ACCOUNT = {"id": "studio", "platform": "instagram", "handle": "studio_daily",
           "created_at": "2026-11-07T00:00:00+00:00", "niche": "podcasts"}
POST_URL = "https://www.instagram.com/reel/STUDIO12345/"
CID = campaign_id("promotefun", URL)
PUBLIC_KEY = "c_" + sha256(CID.encode()).hexdigest()[:16]


def paste(env, **kwargs):
    out = app(env, *add_args(**kwargs))
    assert out == {"ok": True, "id": CID, "status": "added", "reason": None, "updated": False}


def join(env):
    out = app(env, "campaign-joined", "--id", CID)
    assert out == {"ok": True, "id": CID, "key": PUBLIC_KEY, "source": "promotefun",
                   "status": "joined", "already_joined": False}


def cards(env, now=NOW):
    approvals.prepare(env.conn, env.cfg, now)
    out = app(env, "review-list")
    assert out["ok"] is True, out
    return {str(card["id"]): card for card in out["clips"]}


def approve(env, cid, card):
    return app(env, "review-approve", "--id", cid, "--revision", card["revision"])


class _SingleClipEngine:
    """Fake publikclip CLI emitting one clip per source over the real --jsonl protocol."""

    def __init__(self, jobs_dir: Path, index: int) -> None:
        self.jobs_dir = jobs_dir
        self.index = index

    def __call__(self, cmd, *_args, **_kwargs) -> FakeProc:
        argv = [str(x) for x in cmd]
        if "--jsonl" not in argv and not any("publikclip" in x for x in argv):
            raise OSError(f"unexpected subprocess in ready_clip: {argv[:4]}")
        src = argv[argv.index("--jsonl") + 2]
        sha = Path(src).stem.removeprefix("autoclip-")
        job = self.jobs_dir / f"{sha}-{self.index}"
        job.mkdir(parents=True, exist_ok=True)
        mp4 = job / "clip0.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + f"fixture clip {self.index}".encode() + bytes(4096))
        base = float(zlib.crc32(f"{sha}-{self.index}".encode()) % 5000)
        score = round(85.0 - min(self.index, 2000) * 0.001, 4)
        (job / "render.json").write_text(json.dumps({
            "outputs": [{
                "clip": 0, "path": str(mp4), "duration": 32.0, "score": score,
                "best_platform": "instagram", "originality": ["context_card"],
                "caption_preset": "bold", "card_style": "a", "phash": f"ph-{sha}-{self.index}",
                "segments": [{"start": base, "end": base + 32.0}],
            }],
        }), encoding="utf-8")
        (job / "score.json").write_text(json.dumps({
            "clips": [{"hook": f"Studio interview topic {self.index}", "hashtags": ["#studio"], "mode": "spoken"}],
        }), encoding="utf-8")
        return FakeProc([
            json.dumps({"event": "job", "dir": str(job)}),
            json.dumps({"event": "progress", "stage": "transcribe", "message": "done"}),
            json.dumps({"event": "result", "ok": True, "job_dir": str(job)}),
        ], 0)


def ready_clip(env, index):
    source_path = env.cfg.sources_dir / CID / f"source-{index}.mp4"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_bytes = b"\x00\x00\x00\x18ftypmp42" + f"fixture source {index}".encode() + bytes(4096)
    source_path.write_bytes(source_bytes)
    source = Source(campaign_id=CID, path=str(source_path), sha256=sha256(source_bytes).hexdigest())
    db.save_source(env.conn, source)
    repo = Path(env.cfg.publikclip_repo)
    (repo / clip.PROFILE_MARKER).mkdir(parents=True, exist_ok=True)
    campaign = db.get_campaign(env.conn, CID)
    orig_status = campaign.status
    if orig_status != "joined":
        db.set_campaign_status(env.conn, CID, "joined")
    try:
        engine = _SingleClipEngine(env.home / "pk-jobs", index)
        with (
            mock.patch.object(subprocess, "Popen", engine),
            mock.patch.dict(os.environ, {"PUBLIKCLIP_WORKTREE": str(repo)}),
        ):
            rendered = clip.run(env.conn, env.cfg, source, db.get_campaign(env.conn, CID))
    finally:
        if orig_status != "joined":
            db.set_campaign_status(env.conn, CID, orig_status)
    assert len(rendered) == 1, rendered
    rec = rendered[0]
    path = Path(rec.path)
    assert path.is_file() and path.with_suffix(".evidence.json").is_file()
    return str(rec.id), path


def fake_social_edges(monkeypatch):
    uploaded = []
    checks = []

    @contextmanager
    def profile(*_args, **_kwargs):
        yield object(), object()

    def upload(_ctx, _page, *, video, caption, mark_unknown, **_kwargs):
        mark_unknown()
        uploaded.append((Path(video), caption))
        return post_browser.Outcome(post_url=POST_URL, post_id="STUDIO12345", notes=[])

    def verify(url, *_args, **_kwargs):
        checks.append(url)
        return True, "ok"

    monkeypatch.setattr(post_browser, "open_profile", profile)
    monkeypatch.setattr(instagram, "upload_reel", upload)
    monkeypatch.setattr(post, "public_check", lambda url, *a, **kw: verify(url, *a, **kw)[0])
    monkeypatch.setattr(post, "public_check_detail", verify)
    monkeypatch.setattr(approvals, "desktop_mark", lambda: True)
    return uploaded, checks


@pytest.fixture
def world(make_env, monkeypatch):
    clock = FakeClock(NOW).install(monkeypatch)
    env = make_env([ACCOUNT])
    uploaded, checks = fake_social_edges(monkeypatch)
    return env, clock, uploaded, checks


def test_PAC6_local_join_by_cli_and_public_key(world, guards, browser):
    env, _, _, _ = world
    paste(env)
    assert env.rows("SELECT status FROM campaigns WHERE id=?", (CID,)) == [("open",)]
    assert loop.join_stage(env.conn, env.cfg, CID)["status"] == "needs_owner_join"
    assert cli.main(["join", CID, "--owner-joined"]) == 0
    assert cli.main(["campaign-joined", "--id", PUBLIC_KEY]) == 0
    out = app(env, "campaign-joined", "--id", CID)
    assert out["already_joined"] is True
    assert out["key"] == PUBLIC_KEY
    assert app(env, "campaign-joined", "--id", PUBLIC_KEY) == out
    refused(app(env, "campaign-joined", "--id", "no-such-campaign"), "no_such_campaign")
    assert not guards.net
    assert not browser.touched


def test_PAC6_PAC7_render_approve_one_publish_once_and_hand_in(
    world, tmp_path, monkeypatch, guards, browser, capsys, public_footage_metadata
):
    env, clock, uploaded, checks = world
    paste(env, extra=("--footage", WATCH))
    campaign = db.get_campaign(env.conn, CID)
    preview = appdata.preview(env.cfg.db_path, env.home, now=NOW)
    shown = [c for c in preview["campaigns"] if c["title"] == "Studio Craft Podcast"]
    assert len(shown) == 1, (preview["campaigns"], preview["errors"])
    assert shown[0]["status"] == "open"
    assert shown[0]["requirements"] == RULES
    assert (campaign.url, campaign.brief_text) == (URL, RULES)
    source_path = env.cfg.sources_dir / CID / "interview.mp4"
    source_path.parent.mkdir(parents=True)
    source_path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + bytes(4096))
    source = Source(campaign_id=CID, path=str(source_path),
                    sha256=sha256(source_path.read_bytes()).hexdigest())
    db.save_source(env.conn, source)
    renderer = FakePublikclip(tmp_path, None, "ok")
    install_subprocess_router(monkeypatch, tmp_path, fake_pk=renderer)
    repo = EngineRepo(Path(env.cfg.publikclip_repo), ceiling=tmp_path)
    monkeypatch.setenv("PUBLIKCLIP_WORKTREE", str(repo.path))
    assert clip.run(env.conn, env.cfg, source, campaign) == []
    assert renderer.calls == []
    assert not cards(env)
    join(env)
    rendered = clip.run(env.conn, env.cfg, source, db.get_campaign(env.conn, CID))
    assert len(rendered) == 2, env.rows("SELECT id, status FROM clips")
    assert len(renderer.calls) == 1
    files = {str(cid): Path(path) for cid, path in env.rows(
        "SELECT id, path FROM clips WHERE campaign_id=?", (CID,))}
    assert len(files) == 2 and all(path.is_file() for path in files.values())

    db.kv_set(env.conn, "approval_mode:promotefun", "automatic")
    loop.post_stage(env.conn, env.cfg, now=NOW)
    assert uploaded == []
    reviews = cards(env)
    assert set(files) <= reviews.keys(), (files, reviews)
    selected = sorted(files)[-1]
    assert approve(env, selected, reviews[selected]) == {"ok": True, "state": "approved"}
    assert uploaded == []
    loop.post_stage(env.conn, env.cfg, now=NOW)
    clock.advance(timedelta(days=1))
    loop.post_stage(env.conn, env.cfg, now=clock.now())

    assert [path for path, _ in uploaded] == [files[selected]]
    assert "#ad" in uploaded[0][1].lower().split()
    assert checks and set(checks) == {POST_URL}
    assert env.rows("SELECT clip_id, post_url, verified_public FROM posts") == [(selected, POST_URL, 1)]
    loop.submit_stage(env.conn, env.cfg, now=clock.now())
    assert env.rows("SELECT id FROM submissions") == []
    awaiting = cards(env, clock.now())[selected]
    assert (awaiting["state"], awaiting["hand_in_required"], awaiting["handed_in"]) == ("posted", True, False)
    assert (awaiting["post_url"], awaiting["campaign_url"]) == (POST_URL, URL)

    assert cli.main(["campaign-handed-in", "--id", selected]) == 0
    capsys.readouterr()
    assert app(env, "campaign-handed-in", "--id", selected) == {
        "ok": True, "id": selected, "state": "handed_in", "post_url": POST_URL}
    after = cards(env, clock.now())[selected]
    assert (after["state"], after["hand_in_required"], after["handed_in"]) == ("posted", False, True)
    assert env.rows("SELECT campaign_id, status FROM submissions") == [(CID, "submitted")]
    assert not guards.net
    assert not browser.touched


@seed(12106)
@settings(max_examples=10, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(index=st.integers(1, 999), approved_side=st.integers(0, 1),
       mode=st.sampled_from(["automatic", "ask_first", "manual"]),
       change=st.sampled_from(["none", "caption", "bytes", "campaign", "end"]))
@example(index=1, approved_side=0, mode="automatic", change="end")
@example(index=2, approved_side=1, mode="ask_first", change="caption")
@example(index=3, approved_side=1, mode="automatic", change="bytes")
@example(index=4, approved_side=0, mode="automatic", change="campaign")
def test_property_PAC6_only_current_explicit_clip_approval_can_publish(
    make_env, tmp_path, monkeypatch, index, approved_side, mode, change
):
    with monkeypatch.context() as mp, isolated(make_env, tmp_path, [ACCOUNT]) as env:
        clock = FakeClock(NOW).install(mp)
        uploaded, _ = fake_social_edges(mp)
        paste(env)
        join(env)
        db.kv_set(env.conn, "approval_mode:promotefun", mode)
        first, second = ready_clip(env, index), ready_clip(env, index + 1000)
        approved, path = (first, second)[approved_side]
        decision = loop.post_stage(env.conn, env.cfg, now=NOW)
        assert uploaded == []
        reviews = cards(env)
        assert approved in reviews, (decision, reviews)
        card = reviews[approved]
        assert approve(env, approved, card) == {"ok": True, "state": "approved"}
        if change == "caption":
            changed = app(env, "caption-set", "--id", approved, "--title", card["title"],
                          "--caption", "New caption after the approval #ad")
            assert changed["ok"] is True, changed
        if change == "bytes":
            path.write_bytes(path.read_bytes() + b"revised file")
        if change == "campaign":
            changed = app(env, *add_args(rules="Use a practical editing tip and preserve the original context."))
            assert (changed["status"], changed["updated"]) == ("added", True)
        if change == "end":
            assert app(env, "campaign-end", "--id", CID)["status"] == "ended"

        loop.post_stage(env.conn, env.cfg, now=NOW)
        clock.advance(timedelta(days=1))
        loop.post_stage(env.conn, env.cfg, now=clock.now())
        if change == "none":
            assert [file for file, _ in uploaded] == [path]
        else:
            assert uploaded == []


def test_PAC6_PAC7_official_sound_uses_manual_post_then_survives_cleanup(world, monkeypatch):
    env, clock, uploaded, checks = world
    paste(env, rules=f"{RULES} Use the official sound on Instagram.",
          extra=("--min-views", "1000", "--cap-per-post", "4"))
    join(env)
    cid, video = ready_clip(env, 1)
    decision = loop.post_stage(env.conn, env.cfg, now=NOW)
    reviews = cards(env)
    assert cid in reviews, (decision, reviews)
    card = reviews[cid]
    assert approve(env, cid, card)["ok"] is False
    handoff = app(env, "review-manual-post", "--id", cid, "--revision", card["revision"])
    assert handoff["ok"] is True and handoff["video"] == str(video), handoff
    assert uploaded == []
    record = app(env, "review-manual-record", "--id", cid, "--revision", card["revision"],
                 "--url", POST_URL)
    assert record == {"ok": True, "state": "posted", "post_url": POST_URL, "campaign_url": URL,
                      "hand_in_required": True}
    assert POST_URL in checks
    assert env.rows("SELECT id FROM submissions") == []
    def public_metrics(platform, url):
        assert (platform, url) == ("instagram", POST_URL)
        return {"views": 2000, "likes": 85, "comments": 5}

    stats = track.run(env.conn, env.cfg, fetcher=public_metrics, sleep=False)
    assert stats["metrics"] == 1
    assert env.rows("SELECT views FROM metrics") == [(2000,)]
    with (env.cfg.logs_dir / "earnings.csv").open(newline="") as stream:
        assert any(POST_URL in row and "needs hand-in" in row for row in csv.reader(stream))
    views = app(env, "views-list")
    assert views["ok"] is True
    published = next(p for p in views["posts"] if POST_URL in p.values())
    assert "needs hand-in" in published.values()
    assert published["views"] == 2000
    assert published["earned_usd"] == 4.0

    assert app(env, "campaign-end", "--id", CID)["status"] == "ended"
    clock.advance(timedelta(days=60))
    monkeypatch.setattr(janitor, "_list_active_cmdlines", lambda: [])
    janitor.sweep(env.conn, env.cfg, now=clock.now())
    assert not video.exists()
    outstanding = cards(env, clock.now())[cid]
    assert (outstanding["state"], outstanding["hand_in_required"], outstanding["handed_in"]) == (
        "posted", True, False)
    assert (outstanding["post_url"], outstanding["campaign_url"]) == (POST_URL, URL)
    assert env.rows("SELECT post_url FROM posts") == [(POST_URL,)]
    before_submit = {p: p.stat().st_size for p in env.cfg.logs_dir.glob("*.jsonl")}
    loop.submit_stage(env.conn, env.cfg, now=clock.now())
    assert env.rows("SELECT id FROM submissions") == []
    for path in env.cfg.logs_dir.glob("*.jsonl"):
        with path.open("rb") as stream:
            stream.seek(before_submit.get(path, 0))
            assert all(not json.loads(line).get("notify_owner") for line in stream)
    assert app(env, "campaign-handed-in", "--id", cid) == {
        "ok": True, "id": cid, "state": "handed_in", "post_url": POST_URL}


@seed(12107)
@settings(max_examples=12, deadline=None, database=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(repeats=st.integers(1, 5), verified=st.booleans(), url_present=st.booleans(),
       conflict=st.booleans())
@example(repeats=5, verified=True, url_present=True, conflict=False)
@example(repeats=2, verified=True, url_present=True, conflict=True)
@example(repeats=1, verified=False, url_present=True, conflict=False)
def test_property_PAC7_accepts_only_a_verified_link_without_conflict(
    make_env, tmp_path, monkeypatch, repeats, verified, url_present, conflict
):
    with monkeypatch.context() as mp, isolated(make_env, tmp_path, [ACCOUNT]) as env:
        FakeClock(NOW).install(mp)
        fake_social_edges(mp)
        paste(env)
        join(env)
        cid, _ = ready_clip(env, 1)
        loop.post_stage(env.conn, env.cfg, now=NOW)
        assert cid in cards(env)
        pid = env.conn.execute(
            "INSERT INTO posts(clip_id,account_id,platform,idempotency_key,status,post_url,"
            "verified_public,short_confirmed,posted_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (cid, "studio", "instagram", "local-test", "published", POST_URL if url_present else None,
             int(verified), 1, NOW.isoformat()),
        ).lastrowid
        env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (cid,))
        if conflict:
            db.insert_submission(env.conn, post_id=pid, campaign_id=CID, status="rejected",
                                 marketplace_ref="previous-refusal", submitted_at=NOW.isoformat())
        env.conn.commit()
        can_mark = verified and url_present and not conflict
        for _ in range(repeats):
            result = app(env, "campaign-handed-in", "--id", cid)
            if can_mark:
                assert result == {"ok": True, "id": cid, "state": "handed_in", "post_url": POST_URL}
            else:
                refused(result)
        expected = [("submitted",)] if can_mark else [("rejected",)] if conflict else []
        assert env.rows("SELECT status FROM submissions WHERE post_id=?", (pid,)) == expected


def test_PAC7_public_recovery_enables_hand_in_without_reposting(world, guards):
    env, _, uploaded, _ = world
    paste(env)
    join(env)
    cid, _ = ready_clip(env, 1)
    assert cid in cards(env)
    env.conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url,"
        " verified_public, posted_at) VALUES(?,?,?,?,?,?,?,?)",
        (cid, "studio", "instagram", "interrupted-upload", "unknown", POST_URL, 0, NOW.isoformat()),
    )
    env.conn.execute("UPDATE clips SET status='posted' WHERE id=?", (cid,))
    env.conn.commit()
    refused(app(env, "campaign-handed-in", "--id", cid))
    assert env.rows("SELECT id FROM submissions") == []

    def read_public(platform, url):
        assert (platform, url) == ("instagram", POST_URL)
        return {"views": 1920, "likes": 31}

    assert track.run(env.conn, env.cfg, fetcher=read_public, sleep=False)["unknown_resolved"] == 1
    card = cards(env)[cid]
    assert (card["state"], card["hand_in_required"], card["handed_in"], card["post_url"]) == (
        "posted", True, False, POST_URL)
    assert env.rows("SELECT status, verified_public FROM posts") == [("published", 1)]
    loop.submit_stage(env.conn, env.cfg, now=NOW)
    assert env.rows("SELECT id FROM submissions") == []
    assert uploaded == []
    assert not guards.net


def test_PAC6_approval_cannot_move_to_another_active_account(make_env, monkeypatch):
    FakeClock(NOW).install(monkeypatch)
    env = make_env([ACCOUNT, {**ACCOUNT, "id": "backup", "handle": "studio_backup"}])
    uploaded, _ = fake_social_edges(monkeypatch)
    paste(env)
    join(env)
    cid, _ = ready_clip(env, 1)
    card = cards(env)[cid]
    assert approve(env, cid, card) == {"ok": True, "state": "approved"}
    original_account = env.rows("SELECT account_id FROM clip_reviews WHERE clip_id=?", (cid,))[0][0]
    assert original_account in {"studio", "backup"}
    other_account = "backup" if original_account == "studio" else "studio"
    disabled = app(env, "account-set", "--id", original_account, "--posting", "false", "--active", "false")
    assert disabled["ok"] is True, disabled
    loop.post_stage(env.conn, env.cfg.with_current_accounts(), now=NOW, account_id=other_account)
    assert uploaded == []
    assert env.rows("SELECT id FROM posts") == []


def test_PAC6_post_now_preview_refuses_before_review_row_exists(world):
    env, _, uploaded, _ = world
    paste(env)
    join(env)
    cid, _ = ready_clip(env, 1)
    db.kv_set(env.conn, "approval_mode:promotefun", "automatic")
    assert env.rows("SELECT clip_id FROM clip_reviews") == []

    result = app(env, "post-now", "--clip", cid, "--account", "studio", "--dry-run")
    assert result["ok"] is False, result
    assert "approv" in result["error"].lower(), result
    assert env.rows("SELECT clip_id FROM clip_reviews") == []
    assert uploaded == []


UPDATED_RULES = f"{RULES} Keep every clip positive only."
MANUAL_RULES = f"{RULES} Use the official sound on Instagram."
UPDATED_MANUAL_RULES = f"{MANUAL_RULES} Keep every clip positive only."


def _corrupt_evidence(env, path: Path, fault: str, *, updated_rules: str = UPDATED_RULES) -> None:
    ev_path = path.with_suffix(".evidence.json")
    if fault == "missing":
        ev_path.unlink()
        return
    if fault == "older-rules":
        updated = app(env, *add_args(rules=updated_rules))
        assert updated == {"ok": True, "id": CID, "status": "added", "reason": None, "updated": True}, updated
        return
    if fault == "failing-check":
        data = json.loads(ev_path.read_text(encoding="utf-8"))
        data["picture_check"] = {"passed": False, "reason": "Clip failed campaign rule check."}
        data["exclude_reason"] = "Clip failed campaign rule check."
        ev_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
        return
    raise AssertionError(f"unknown fault: {fault}")


@pytest.mark.parametrize("fault", ["missing", "older-rules", "failing-check"])
def test_PAC6_review_list_hides_pasted_clip_without_fresh_passing_evidence(world, fault):
    env, _, uploaded, _ = world
    paste(env)
    join(env)
    cid, path = ready_clip(env, 1)
    _corrupt_evidence(env, path, fault)
    db.kv_set(env.conn, "approval_mode:promotefun", "automatic")

    loop.post_stage(env.conn, env.cfg, now=NOW)
    assert cid not in cards(env)
    assert uploaded == []
    assert env.rows("SELECT id FROM posts") == []


@pytest.mark.parametrize("fault", ["missing", "older-rules", "failing-check"])
def test_PAC6_approval_refuses_pasted_clip_without_fresh_passing_evidence(world, fault):
    env, _, uploaded, _ = world
    paste(env)
    join(env)
    cid, path = ready_clip(env, 1)
    before = cards(env)
    assert cid in before
    _corrupt_evidence(env, path, fault)

    after = cards(env)
    target = after.get(cid, before[cid])
    assert approve(env, cid, target)["ok"] is False
    assert env.rows("SELECT clip_id FROM clip_reviews WHERE state='approved'") == []
    loop.post_stage(env.conn, env.cfg, now=NOW)
    assert uploaded == []
    assert env.rows("SELECT id FROM posts") == []


@pytest.mark.parametrize("fault", ["missing", "older-rules", "failing-check"])
def test_PAC6_manual_post_refuses_pasted_clip_without_fresh_passing_evidence(world, fault):
    env, _, uploaded, _ = world
    paste(env, rules=MANUAL_RULES)
    join(env)
    cid, path = ready_clip(env, 1)
    before = cards(env)
    assert cid in before
    _corrupt_evidence(env, path, fault, updated_rules=UPDATED_MANUAL_RULES)

    after = cards(env)
    target = after.get(cid, before[cid])
    assert app(env, "review-manual-post", "--id", cid, "--revision", target["revision"])["ok"] is False
    assert app(env, "review-manual-record", "--id", cid, "--revision", target["revision"],
               "--url", POST_URL)["ok"] is False
    assert uploaded == []
    assert env.rows("SELECT id FROM posts") == []


@pytest.mark.parametrize("fault", ["missing", "older-rules", "failing-check"])
def test_PAC6_posting_refuses_pasted_clip_without_fresh_passing_evidence(world, fault):
    env, _, uploaded, _ = world
    paste(env)
    join(env)
    cid, path = ready_clip(env, 1)
    if fault == "older-rules":
        _corrupt_evidence(env, path, fault)
        stale_card = cards(env).get(cid)
        if stale_card is not None:
            approve(env, cid, stale_card)
    else:
        card = cards(env)[cid]
        assert approve(env, cid, card) == {"ok": True, "state": "approved"}
        _corrupt_evidence(env, path, fault)

    loop.post_stage(env.conn, env.cfg, now=NOW)
    assert uploaded == []
    assert env.rows("SELECT id FROM posts") == []
    direct = app(env, "post-now", "--clip", cid, "--account", "studio")
    assert direct["ok"] is False, direct
    assert uploaded == []
    assert env.rows("SELECT id FROM posts") == []
