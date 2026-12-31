"""Profile-rule verdicts (plain, music, and action clips) are source verdicts, not crashes.

Written strictly from the behavioural rule and existing test kits (test_noclip_reasons.py,
test_fixer_env_verdicts.py, test_source_verdicts.py, test_unscoreable_source_verdict.py).

Rules verified through public behaviour (real loop, real clip classification, real self-heal,
real fixer CLI; only the engine subprocess and coding agent are faked):
  1. Ending a source with "autoclip: no clip passed the profile rules (...)",
     "autoclip: no music clip passed the profile rules (...)", or
     "autoclip: no action clip passed the profile rules (...)" (with or without a trailing period)
     marks that source as having no usable clip, stores the reasons and their counts, never tries
     that source again, and moves on to the next source of the same campaign and other campaigns.
  2. Four or more such answers in a row never pause the render lane and never start the fixer.
  3. A past pause caused by such an answer (the "no action clip" text, status needs_owner) is
     lifted by the bot itself on its next start or cycle.
  4. A real engine crash (other text) repeated three times still pauses the render lane, and that
     pause stays across subsequent starts or cycles.
"""
from __future__ import annotations

import importlib
import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from loopclock import FakeClock
from loopkit import _patch_everywhere, loop_accounts, neutralize_stages, utcnow  # noqa: F401
from selfimprovekit import (
    AGENT_EDIT,
    EM_DASH,
    GREEN,
    NOW,
    FakeAgent,
    FakeTests,
    FixWorld,
    capture_n,
    insert_signature,
    set_status,
    sig_row,
)
from test_fixer_env_verdicts import (
    captured_verdict_sig,
    cli,
    row_only_verdict_sig,
    run_watch_once,
)
from test_noclip_reasons import (  # noqa: F401
    _REAL_CALL,
    _REAL_CHECK_CALL,
    _REAL_CHECK_OUTPUT,
    _REAL_POPEN,
    _REAL_RUN,
    EngineRepo,
    FakePublikclip,
    meta_of,
    now,
)
from test_source_verdicts import (  # noqa: F401
    _plenty_of_disk,
    add_campaign,
    add_joined,
    add_source_file,
    fail_clip,
    job_cid,
    job_sha,
    kv,
    log_records,
    noclip,
    render_muted,
    signatures,
    use_settings,
)

ACTION_REASON = "clip 0: dark_or_silent_window; clip 1: dark_or_silent_window"
ACTION_COUNTS = {"dark_or_silent_window": 2}
ACTION_MSG_DOT = f"autoclip: no action clip passed the profile rules ({ACTION_REASON})."
ACTION_MSG_NODOT = f"autoclip: no action clip passed the profile rules ({ACTION_REASON})"

ACTION_MULTI_REASON = "clip 0: dark_or_silent_window, low_motion; clip 1: dark_or_silent_window"
ACTION_MULTI_COUNTS = {"dark_or_silent_window": 2, "low_motion": 1}
ACTION_MULTI_NODOT = f"autoclip: no action clip passed the profile rules ({ACTION_MULTI_REASON})"

PLAIN_REASON = "clip 0: originality_two_layer_share; clip 1: dead_air_first_2s, originality_two_layer_share"
PLAIN_COUNTS = {"originality_two_layer_share": 2, "dead_air_first_2s": 1}
PLAIN_MSG_DOT = f"autoclip: no clip passed the profile rules ({PLAIN_REASON})."
PLAIN_MSG_NODOT = f"autoclip: no clip passed the profile rules ({PLAIN_REASON})"

MUSIC_REASON = "clip 0: music_overlap, beat_drift; clip 1: music_overlap"
MUSIC_COUNTS = {"music_overlap": 2, "beat_drift": 1}
MUSIC_MSG_DOT = f"autoclip: no music clip passed the profile rules ({MUSIC_REASON})."
MUSIC_MSG_NODOT = f"autoclip: no music clip passed the profile rules ({MUSIC_REASON})"

MUTING_STATUSES = ("muted", "fixing", "ready", "fix_failed", "needs_owner", "promoted")
UNMUTE_EVENT = "lane unmuted: failure is now a source verdict"


@pytest.fixture(autouse=True)
def _not_in_loop(monkeypatch):
    monkeypatch.delenv("AUTOCLIP_IN_LOOP", raising=False)


@pytest.fixture(scope="module")
def shared_engine_repo(tmp_path_factory):
    """One read-only temp git repo standing in for the publikclip engine checkout."""
    root = tmp_path_factory.mktemp("action-verdict-engine")
    repo = EngineRepo(root / "publikclip", ceiling=root)
    return repo, root


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def fixer():
    return importlib.import_module("autoclip.fixer")


def _install_router(monkeypatch, roots: list[Path], fake_pk: FakePublikclip | None = None) -> None:
    """Allow real git inside temp roots, route publikclip to fake_pk, block everything else."""
    resolved = [r.resolve() for r in roots]

    def inside(p) -> bool:
        try:
            q = Path(p).resolve()
        except OSError:
            return False
        return any(q == root or root in q.parents for root in resolved)

    def dispatch(cmd, *a, **k):
        argv = [str(cmd)] if isinstance(cmd, (str, os.PathLike)) else [str(x) for x in cmd]
        first = Path(argv[0]).name.lower() if argv else ""
        if first in ("git", "git.exe"):
            cwd = k.get("cwd")
            if "-C" in argv and argv.index("-C") + 1 < len(argv):
                cwd = argv[argv.index("-C") + 1]
            if cwd is None or not inside(cwd):
                raise OSError(f"git outside temp dir blocked: {argv[:4]} cwd={cwd}")
            kw = dict(k)
            child_env = dict(os.environ if kw.get("env") is None else kw["env"])
            ceiling = next((r for r in resolved if Path(cwd).resolve() == r or r in Path(cwd).resolve().parents), resolved[0])
            child_env["GIT_CEILING_DIRECTORIES"] = str(ceiling)
            kw["env"] = child_env
            return _REAL_POPEN(cmd, *a, **kw)
        if fake_pk is not None and ("--jsonl" in argv or any("publikclip" in x for x in argv)):
            return fake_pk(cmd, *a, **k)
        raise OSError(f"subprocess is blocked in test: {argv[:4]}")

    monkeypatch.setattr(subprocess, "Popen", dispatch)
    monkeypatch.setattr(subprocess, "run", _REAL_RUN)
    monkeypatch.setattr(subprocess, "call", _REAL_CALL)
    monkeypatch.setattr(subprocess, "check_call", _REAL_CHECK_CALL)
    monkeypatch.setattr(subprocess, "check_output", _REAL_CHECK_OUTPUT)


@pytest.fixture
def engine_env(make_env, monkeypatch, public, tmp_path, shared_engine_repo):
    """Real sqlite DB, real git engine repo, real clip.run, other stages neutralized."""
    import autoclip.clip as clipmod
    from autoclip import config

    repo, repo_root = shared_engine_repo
    public.result = False
    e = make_env(loop_accounts())
    monkeypatch.setenv("PUBLIKCLIP_REPO", str(repo.path))
    monkeypatch.setenv("PUBLIKCLIP_WORKTREE", str(repo.path))
    real_clip_run = clipmod.run
    neutralize_stages(monkeypatch)
    monkeypatch.setattr(clipmod, "run", real_clip_run)
    use_settings(e, top_n_campaigns=10, update_check_min=0)
    e.cfg = config.load()
    _install_router(monkeypatch, [tmp_path, repo_root], fake_pk=None)
    return e, repo


@pytest.fixture
def pk(monkeypatch, tmp_path, shared_engine_repo):
    _repo, repo_root = shared_engine_repo

    def install(behaviours: dict[str, str] | None = None, default: str = "ok") -> FakePublikclip:
        fake = FakePublikclip(tmp_path, behaviours, default)
        _install_router(monkeypatch, [tmp_path, repo_root], fake_pk=fake)
        return fake

    return install


@pytest.fixture
def fixer_world(tmp_path, make_env, monkeypatch, public, fixer, shared_engine_repo):
    """Throwaway home wired for both the real loop (fake engine subprocess) and real fixer CLI (fake agent)."""
    import autoclip.clip as clipmod
    from autoclip import config

    repo, repo_root = shared_engine_repo

    def _make():
        public.result = False
        e = make_env(loop_accounts())
        monkeypatch.setenv("PUBLIKCLIP_REPO", str(repo.path))
        monkeypatch.setenv("PUBLIKCLIP_WORKTREE", str(repo.path))
        real_clip_run = clipmod.run
        neutralize_stages(monkeypatch)
        monkeypatch.setattr(clipmod, "run", real_clip_run)
        use_settings(e, top_n_campaigns=10, update_check_min=0)
        e.cfg = config.load()

        fw = FixWorld(tmp_path, e)
        path = fw.env.home / "accounts.yaml"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["settings"] = {**(data.get("settings") or {}), **fw.cfg.settings}
        path.write_text(json.dumps(data), encoding="utf-8")

        probe = SimpleNamespace(agent=FakeAgent(AGENT_EDIT), tests=FakeTests(GREEN))
        real_fixer_run = fixer.run

        def wrapped(conn, cfg, **kw):
            kw.update(agent=probe.agent, git=fw.git, tests=probe.tests)
            return real_fixer_run(conn, cfg, **kw)

        monkeypatch.setattr(fixer, "run", wrapped)
        fw.probe = probe
        fw.engine_repo = repo
        fw.engine_root = repo_root
        return fw

    return _make


def _prepare_loop_cycle(monkeypatch, *, stub_heavy: bool = False) -> None:
    """Keep clip.run and (by default) heavy_job real; neutralize only network/browser stages and git update checks."""
    from autoclip import clip as clipmod
    from autoclip import loop as loopmod
    from autoclip import post as postmod
    from autoclip import selfupdate
    from autoclip import submit as submitmod

    real_clip_run = clipmod.run
    real_heavy_job = loopmod.heavy_job
    neutralize_stages(monkeypatch)
    monkeypatch.setattr(clipmod, "run", real_clip_run)
    _patch_everywhere(monkeypatch, selfupdate.check_for_update, lambda *a, **k: [])
    monkeypatch.setattr(selfupdate, "check_for_update", lambda *a, **k: [])
    if hasattr(selfupdate, "record_start_heads"):
        _patch_everywhere(monkeypatch, selfupdate.record_start_heads, lambda *a, **k: None)
        monkeypatch.setattr(selfupdate, "record_start_heads", lambda *a, **k: None)
    if hasattr(postmod, "recheck_unknown"):
        _patch_everywhere(monkeypatch, postmod.recheck_unknown, lambda *a, **k: None)
    if hasattr(submitmod, "submit"):
        _patch_everywhere(monkeypatch, submitmod.submit, lambda *a, **k: None)
    if stub_heavy:
        noop = lambda *a, **k: "noop"
        _patch_everywhere(monkeypatch, loopmod.heavy_job, noop)
        monkeypatch.setattr(loopmod, "heavy_job", noop)
    else:
        monkeypatch.setattr(loopmod, "heavy_job", real_heavy_job)


def _run_loop_cycle(
    env,
    loop,
    monkeypatch,
    *,
    once: bool = True,
    max_ticks: int | None = None,
    stub_heavy: bool = False,
) -> int:
    _prepare_loop_cycle(monkeypatch, stub_heavy=stub_heavy)
    code = loop.run(env.cfg, once=once, max_ticks=max_ticks, sleep=lambda _s: None)
    assert code == 0, f"expected clean loop exit 0, got {code}"
    return code


def _plant_pause(env, sh, sig: str, raw_error: str, *, lane: str = "render", status: str = "needs_owner") -> None:
    """Plant a historical fix_signatures pause row using the real normalized message format."""
    insert_signature(env.conn, sig, stage="render", lane=lane, status=status, count=3, muted_at=NOW)
    set_status(
        env.conn,
        sig,
        status,
        error_type="RuntimeError",
        error_norm=sh.normalize_message(raw_error),
    )


def _seed_pending_verify_fix(env, sig: str, *, lane: str = "render") -> None:
    """Seed a promoted/picked-up render fix waiting in status pending_verify with verified_at unset."""
    insert_signature(env.conn, sig, stage="render", lane=lane, status="pending_verify", count=3, last_seen=NOW)
    env.conn.execute(
        "INSERT INTO fix_attempts(sig,cycle,bundle_id,repo,branch,base_sha,head_sha,agent,started_at,finished_at,"
        "status,tests_passed,tests_summary,diff_stat,violations,pushed,log_path) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (sig, 1, None, "autoclip", f"fix/{sig}", "0" * 40, "1" * 40, "agent", NOW.isoformat(),
         NOW.isoformat(), "ready", 1, "10 passed", "1 file", "[]", 1, None),
    )
    attempt_id = env.conn.execute("SELECT id FROM fix_attempts WHERE sig=?", (sig,)).fetchone()["id"]
    env.conn.execute(
        "INSERT INTO fix_promotions(sig,attempt_id,repo,base_branch,merged_sha,pushed,promoted_at,"
        "picked_up_at,picked_up_sha,verified_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (sig, attempt_id, "autoclip", "deploy", "1" * 40, 1, NOW.isoformat(), NOW.isoformat(), "1" * 40, None),
    )
    env.conn.commit()


def _promo_row(env, sig: str) -> dict:
    return dict(env.conn.execute("SELECT * FROM fix_promotions WHERE sig=?", (sig,)).fetchone())


def _write_bundle(env, sig: str, bundle_id: str, *, message: str, normalized: str, created_at, attempt: int = 1,
                  lane: str = "render", stage: str = "render") -> Path:
    fixes_dir = env.home / "fixes"
    fixes_dir.mkdir(parents=True, exist_ok=True)
    path = fixes_dir / f"{bundle_id}.json"
    payload = {
        "schema": 1,
        "id": bundle_id,
        "created_at": created_at.isoformat(),
        "signature": sig,
        "stage": stage,
        "lane": lane,
        "error": {"type": "RuntimeError", "message": message, "normalized": normalized},
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    env.conn.execute(
        "INSERT INTO fix_bundles(id,sig,stage,path,created_at,attempt,git_sha) VALUES (?,?,?,?,?,?,?)",
        (bundle_id, sig, stage, str(path), created_at.isoformat(), attempt, None),
    )
    env.conn.commit()
    return path


def _unmute_events(env) -> list[dict]:
    return [r for r in log_records(env) if r.get("msg") == UNMUTE_EVENT]


# ==========================================================================================================
# 1. Source marked as no usable clip, reasons and counts kept, never retried, loop moves on
# ==========================================================================================================
@pytest.mark.parametrize(
    "msg, expected_reason, expected_counts",
    [
        pytest.param(ACTION_MSG_DOT, ACTION_REASON, ACTION_COUNTS, id="action-with-period"),
        pytest.param(ACTION_MSG_NODOT, ACTION_REASON, ACTION_COUNTS, id="action-no-period"),
        pytest.param(PLAIN_MSG_DOT, PLAIN_REASON, PLAIN_COUNTS, id="plain-with-period"),
        pytest.param(PLAIN_MSG_NODOT, PLAIN_REASON, PLAIN_COUNTS, id="plain-no-period"),
        pytest.param(MUSIC_MSG_DOT, MUSIC_REASON, MUSIC_COUNTS, id="music-with-period"),
        pytest.param(MUSIC_MSG_NODOT, MUSIC_REASON, MUSIC_COUNTS, id="music-no-period"),
    ],
)
def test_verdict_marks_noclip_keeps_reason_and_counts_and_never_retries(
    engine_env, loop, sh, pk, now, msg, expected_reason, expected_counts
):
    env, repo = engine_env
    add_joined(env, "cr-a")
    sha, _ = add_source_file(env, "cr-a", "src0")
    fake = pk({sha: f"raw:{msg}"})

    loop.heavy_job(env.cfg)

    assert kv(env, f"noclip:{sha}") == expected_reason
    meta = meta_of(env, sha)
    assert meta is not None, "noclip_meta:<sha> must record structured reject counts"
    assert meta["counts"] == expected_counts
    assert meta["retries"] == 0
    assert meta["engine_head"] == repo.head()
    assert fail_clip(env) == {}, "a profile verdict must not increment fail:clip"
    assert signatures(env) == [], "a profile verdict must not record a self-heal signature"
    assert render_muted(env, sh) is None

    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None
    for _ in range(3):
        loop.heavy_job(env.cfg)
    assert fake.calls == [sha], f"source must be tried once and never retried, got {fake.calls}"


@pytest.mark.parametrize("suffix", [".", ""], ids=["with-period", "no-period"])
def test_action_verdict_meta_counts_exact_across_several_clips_and_two_reasons_on_one_clip(
    engine_env, loop, sh, pk, now, suffix
):
    env, repo = engine_env
    add_joined(env, "cr-counts")
    sha, _ = add_source_file(env, "cr-counts", "src-counts")
    reason = (
        "clip 0: dark_or_silent_window, low_motion; "
        "clip 1: dark_or_silent_window; "
        "clip 2: dark_or_silent_window, audio_clipping; "
        "clip 3: low_motion, audio_clipping"
    )
    expected_counts = {
        "dark_or_silent_window": 3,
        "low_motion": 2,
        "audio_clipping": 2,
    }
    msg = f"autoclip: no action clip passed the profile rules ({reason}){suffix}"
    fake = pk({sha: f"raw:{msg}"})

    loop.heavy_job(env.cfg)

    assert kv(env, f"noclip:{sha}") == reason
    meta = meta_of(env, sha)
    assert meta is not None
    assert meta["counts"] == expected_counts
    assert meta["retries"] == 0
    assert meta["engine_head"] == repo.head()
    assert fail_clip(env) == {}
    assert signatures(env) == []
    assert render_muted(env, sh) is None
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None
    loop.heavy_job(env.cfg)
    assert fake.calls == [sha]


def test_action_verdict_moves_on_within_same_campaign_and_across_other_campaigns(engine_env, loop, sh, pk, now):
    env, _repo = engine_env
    add_joined(env, "cr-a", score=90)
    a0, _ = add_source_file(env, "cr-a", "a0")
    a1, _ = add_source_file(env, "cr-a", "a1")

    add_joined(env, "cr-b", score=80)
    b0, _ = add_source_file(env, "cr-b", "b0")
    b1, _ = add_source_file(env, "cr-b", "b1")

    fake = pk({
        a0: f"raw:{ACTION_MSG_DOT}",
        a1: "ok",
        b0: f"raw:{ACTION_MULTI_NODOT}",
        b1: "ok",
    })

    # Step 1: a0 gets action verdict; loop immediately queues a1 from the same campaign.
    loop.heavy_job(env.cfg)
    assert kv(env, f"noclip:{a0}") == ACTION_REASON
    assert meta_of(env, a0)["counts"] == ACTION_COUNTS
    nxt = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert nxt is not None and nxt[0] == "clip" and job_cid(nxt) == "cr-a" and job_sha(nxt) == a1

    # Step 2: a1 renders cleanly; loop moves on to b0 in the other campaign.
    loop.heavy_job(env.cfg)
    assert kv(env, f"clipped:{a1}") == "2"
    nxt = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert nxt is not None and nxt[0] == "clip" and job_cid(nxt) == "cr-b" and job_sha(nxt) == b0

    # Step 3: b0 gets action verdict without period; loop queues b1.
    loop.heavy_job(env.cfg)
    assert kv(env, f"noclip:{b0}") == ACTION_MULTI_REASON
    assert meta_of(env, b0)["counts"] == ACTION_MULTI_COUNTS
    nxt = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert nxt is not None and nxt[0] == "clip" and job_cid(nxt) == "cr-b" and job_sha(nxt) == b1

    # Step 4: b1 renders cleanly; nothing remains and rejected sources are never tried again.
    loop.heavy_job(env.cfg)
    assert kv(env, f"clipped:{b1}") == "2"
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None
    loop.heavy_job(env.cfg)

    assert fake.calls == [a0, a1, b0, b1]
    assert fail_clip(env) == {}
    assert signatures(env) == []
    assert render_muted(env, sh) is None


def test_campaign_exhausted_by_action_verdicts_still_renders_other_campaign_and_frees_join_gate(
    engine_env, loop, sh, pk, now
):
    env, _repo = engine_env
    add_joined(env, "cr-a", score=90)
    a0, _ = add_source_file(env, "cr-a", "a0")
    a1, _ = add_source_file(env, "cr-a", "a1")

    add_joined(env, "cr-b", score=80)
    b0, _ = add_source_file(env, "cr-b", "b0")

    add_campaign(env, "cr-c", score=70)

    fake = pk({
        a0: f"raw:{ACTION_MSG_DOT}",
        a1: f"raw:{ACTION_MSG_NODOT}",
        b0: "ok",
    })

    for _ in range(3):
        loop.heavy_job(env.cfg)

    assert fake.calls == [a0, a1, b0]
    assert kv(env, f"noclip:{a0}") == ACTION_REASON
    assert kv(env, f"noclip:{a1}") == ACTION_REASON
    assert meta_of(env, a0)["counts"] == ACTION_COUNTS
    assert meta_of(env, a1)["counts"] == ACTION_COUNTS
    assert kv(env, f"clipped:{b0}") == "2"
    assert loop.pending_joined(env.conn) == []
    nxt = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert nxt is not None and nxt[0] == "join" and job_cid(nxt) == "cr-c"
    assert fail_clip(env) == {}
    assert signatures(env) == []
    assert render_muted(env, sh) is None


@pytest.mark.parametrize(
    "msg",
    [
        pytest.param(ACTION_MSG_DOT, id="action"),
        pytest.param(PLAIN_MSG_DOT, id="plain"),
        pytest.param(MUSIC_MSG_DOT, id="music"),
    ],
)
def test_no_usable_clip_does_not_verify_pending_fix_until_real_clip_renders(
    engine_env, loop, sh, pk, monkeypatch, msg
):
    clock = FakeClock(NOW).install(monkeypatch)
    env, _repo = engine_env
    sig = "pv0000000001"
    _seed_pending_verify_fix(env, sig, lane="render")

    add_joined(env, "cr-pv", score=90)
    bad_sha, _ = add_source_file(env, "cr-pv", "noclip0")
    good_sha, _ = add_source_file(env, "cr-pv", "good0")
    fake = pk({bad_sha: f"raw:{msg}", good_sha: "ok"})

    # First source produces no usable clip: fix must stay pending_verify with no verified_at timestamp.
    loop.heavy_job(env.cfg)
    assert kv(env, f"noclip:{bad_sha}") is not None
    assert sig_row(env.conn, sig)["status"] == "pending_verify"
    assert _promo_row(env, sig)["verified_at"] is None
    assert sh.lane_muted(env.conn, "render") is None

    # Second source produces real clips: fix is now verified and gets a verified_at timestamp.
    clock.advance(timedelta(minutes=3))
    loop.heavy_job(env.cfg)
    assert kv(env, f"clipped:{good_sha}") == "2"
    assert fake.calls == [bad_sha, good_sha]
    assert sig_row(env.conn, sig)["status"] == "verified"
    verified_at = _promo_row(env, sig)["verified_at"]
    assert isinstance(verified_at, str) and len(verified_at) > 0


# ==========================================================================================================
# 2. Four or more verdict answers in a row never pause render and never start the fixer
# ==========================================================================================================
def test_five_verdicts_in_a_row_never_pause_render_lane_and_never_start_fixer(
    fixer_world, loop, sh, capsys, monkeypatch, tmp_path
):
    clock = FakeClock(NOW).install(monkeypatch)
    fw = fixer_world()
    env = fw.env

    add_joined(env, "cr-a", score=90)
    s0, _ = add_source_file(env, "cr-a", "s0")
    s1, _ = add_source_file(env, "cr-a", "s1")
    s2, _ = add_source_file(env, "cr-a", "s2")
    s3, _ = add_source_file(env, "cr-a", "s3")

    add_joined(env, "cr-b", score=80)
    s4, _ = add_source_file(env, "cr-b", "s4")
    s5, _ = add_source_file(env, "cr-b", "s5")

    fake = FakePublikclip(
        tmp_path,
        {
            s0: f"raw:{ACTION_MSG_DOT}",
            s1: f"raw:{ACTION_MSG_NODOT}",
            s2: f"raw:{PLAIN_MSG_DOT}",
            s3: f"raw:{MUSIC_MSG_NODOT}",
            s4: f"raw:{ACTION_MULTI_NODOT}",
            s5: "ok",
        },
        default="fault",
    )
    _install_router(monkeypatch, [tmp_path, fw.engine_root], fake_pk=fake)

    for _ in range(5):
        loop.heavy_job(fw.cfg)
        clock.advance(timedelta(minutes=3))

    assert fake.calls == [s0, s1, s2, s3, s4]
    assert set(noclip(env)) == {s0, s1, s2, s3, s4}
    assert meta_of(env, s0)["counts"] == ACTION_COUNTS
    assert meta_of(env, s1)["counts"] == ACTION_COUNTS
    assert meta_of(env, s2)["counts"] == PLAIN_COUNTS
    assert meta_of(env, s3)["counts"] == MUSIC_COUNTS
    assert meta_of(env, s4)["counts"] == ACTION_MULTI_COUNTS
    assert fail_clip(env) == {}
    assert signatures(env) == []
    assert sh.lane_muted(fw.conn, "render") is None

    # Fixer watch finds nothing and never invokes the coding agent.
    code, out, _err = run_watch_once(env, capsys, monkeypatch)
    assert code == 0
    assert "no candidates" in out
    assert fw.probe.agent.calls == []

    # Render lane stays open for the 6th source in cr-b.
    job = loop.pick_heavy_job(fw.conn, fw.cfg, clock.now())
    assert job is not None and job[0] == "clip" and job_sha(job) == s5
    loop.heavy_job(fw.cfg)
    assert kv(env, f"clipped:{s5}") == "2"
    assert fake.calls == [s0, s1, s2, s3, s4, s5]


@pytest.mark.parametrize("msg", [ACTION_MSG_DOT, ACTION_MSG_NODOT], ids=["action-dot", "action-nodot"])
def test_action_verdict_never_mutes_in_selfheal_and_is_rejected_by_fixer(
    fixer_world, sh, capsys, monkeypatch, msg
):
    fw = fixer_world()
    wrapped = f"publikclip failed: {msg}"

    # Even if selfheal.capture sees the action verdict text 5 times directly, it never mutes render.
    results = capture_n(fw.conn, fw.cfg, 5, stage="render", lane="render", message=wrapped, start=NOW)
    assert results and not any(r.muted or r.status == "muted" for r in results)
    assert sh.lane_muted(fw.conn, "render") is None

    # Even if a legacy muted row exists for that action verdict text, fixer watch and fixer run refuse it.
    sig = captured_verdict_sig(fw, wrapped, status="muted", stage="render", lane="render")
    code, out, _err = run_watch_once(fw.env, capsys, monkeypatch)
    assert code == 0 and "no candidates" in out
    assert fw.probe.agent.calls == [] and fw.attempts(sig) == []

    code, out, err = cli(fw.env, capsys, "fixes", "run", "--sig", sig)
    assert code == 2
    assert f"sig {sig} is a content verdict, not a code fault; not attempted" in out + err
    assert EM_DASH not in out + err
    assert fw.probe.agent.calls == [] and fw.attempts(sig) == []


def test_row_only_legacy_action_verdict_needs_owner_is_refused_by_fixer(fixer_world, capsys, monkeypatch):
    fw = fixer_world()
    wrapped = f"publikclip failed: {ACTION_MSG_DOT}"
    sig = row_only_verdict_sig(fw, wrapped, status="needs_owner", sig="ac01ac01ac01")

    code, out, _err = run_watch_once(fw.env, capsys, monkeypatch)
    assert code == 0 and "no candidates" in out
    assert fw.probe.agent.calls == [] and fw.attempts(sig) == []

    code, out, err = cli(fw.env, capsys, "fixes", "run", "--sig", sig)
    assert code == 2
    assert "content verdict" in out + err
    assert fw.probe.agent.calls == []


# ==========================================================================================================
# 3. Past pause from "no action clip" (status needs_owner) is lifted by the bot on next start/cycle
# ==========================================================================================================
@pytest.mark.parametrize(
    "msg",
    [
        pytest.param(ACTION_MSG_DOT, id="action-with-period"),
        pytest.param(ACTION_MSG_NODOT, id="action-no-period"),
    ],
)
def test_past_needs_owner_action_pause_is_lifted_on_next_loop_start_and_resumes_clipping(
    engine_env, loop, sh, pk, monkeypatch, msg
):
    clock = FakeClock(NOW).install(monkeypatch)
    env, _repo = engine_env
    add_joined(env, "cr-wait", score=90)
    sha, _ = add_source_file(env, "cr-wait", "waiting0")

    sig = "ac7000000001"
    _plant_pause(env, sh, sig, f"publikclip failed: {msg}", lane="render", status="needs_owner")

    # Before the bot starts, the render lane is paused and blocks the waiting source.
    assert sh.lane_muted(env.conn, "render") == sig
    assert loop.pick_heavy_job(env.conn, env.cfg, clock.now()) is None

    fake = pk({sha: "ok"})

    # Next bot cycle (once=True waits for heavy_job) lifts the needs_owner pause and renders the waiting source.
    with monkeypatch.context() as mp:
        _run_loop_cycle(env, loop, mp, once=True, stub_heavy=False)

    assert sh.lane_muted(env.conn, "render") is None
    row = sig_row(env.conn, sig)
    assert row["status"] not in MUTING_STATUSES, f"expected pause lifted, got status={row['status']!r}"
    evs = _unmute_events(env)
    assert len(evs) == 1 and evs[0].get("sig") == sig and evs[0].get("lane") == "render"
    assert kv(env, f"clipped:{sha}") == "2"
    assert fake.calls == [sha]

    # A second loop start/cycle is idempotent and does not log another unmute.
    clock.advance(timedelta(minutes=5))
    with monkeypatch.context() as mp:
        _run_loop_cycle(env, loop, mp, once=False, max_ticks=1, stub_heavy=True)
    assert len(_unmute_events(env)) == 1


@pytest.mark.parametrize(
    "msg",
    [
        pytest.param(PLAIN_MSG_DOT, id="plain-with-period"),
        pytest.param(MUSIC_MSG_DOT, id="music-with-period"),
    ],
)
def test_past_needs_owner_plain_and_music_pauses_are_also_lifted_on_loop_start(
    engine_env, loop, sh, monkeypatch, msg
):
    FakeClock(NOW).install(monkeypatch)
    env, _repo = engine_env
    sig = "ac7000000002"
    _plant_pause(env, sh, sig, f"publikclip failed: {msg}", lane="render", status="needs_owner")
    assert sh.lane_muted(env.conn, "render") == sig

    _run_loop_cycle(env, loop, monkeypatch, once=False, max_ticks=1, stub_heavy=True)

    assert sh.lane_muted(env.conn, "render") is None
    assert sig_row(env.conn, sig)["status"] not in MUTING_STATUSES


def test_lifting_past_action_pause_leaves_coexisting_real_crash_pause_intact(
    engine_env, loop, sh, monkeypatch
):
    FakeClock(NOW).install(monkeypatch)
    env, _repo = engine_env

    sig_action = "ac7000000003"
    sig_crash = "ac7000000004"
    _plant_pause(env, sh, sig_action, f"publikclip failed: {ACTION_MSG_DOT}", lane="render", status="needs_owner")
    _plant_pause(
        env,
        sh,
        sig_crash,
        "publikclip failed: ffmpeg exited with code 1 while rendering clip 0",
        lane="render",
        status="needs_owner",
    )

    _run_loop_cycle(env, loop, monkeypatch, once=False, max_ticks=1, stub_heavy=True)

    assert sig_row(env.conn, sig_action)["status"] not in MUTING_STATUSES
    assert sig_row(env.conn, sig_crash)["status"] == "needs_owner"
    assert sh.lane_muted(env.conn, "render") == sig_crash
    evs = _unmute_events(env)
    assert len(evs) == 1 and evs[0].get("sig") == sig_action


def test_past_verdict_pauses_in_different_lanes_and_statuses_are_all_lifted_together(
    engine_env, loop, sh, monkeypatch
):
    FakeClock(NOW).install(monkeypatch)
    env, _repo = engine_env

    to_lift = [
        ("ac7000000011", "render", "needs_owner", f"publikclip failed: {ACTION_MSG_DOT}"),
        ("ac7000000012", "post:instagram", "muted", f"publikclip failed: {MUSIC_MSG_NODOT}"),
        ("ac7000000013", "join:contentrewards", "fix_failed", f"publikclip failed: {PLAIN_MSG_DOT}"),
    ]
    to_keep = [
        (
            "ac7000000014",
            "post:youtube",
            "needs_owner",
            "publikclip failed: ffmpeg exited with code 1 while rendering clip 0",
        ),
        (
            "ac7000000015",
            "scout:whop",
            "muted",
            "publikclip failed: profile rules file missing (no usable clip)",
        ),
    ]

    for sig, lane, status, err in [*to_lift, *to_keep]:
        _plant_pause(env, sh, sig, err, lane=lane, status=status)
        assert sh.lane_muted(env.conn, lane) == sig

    _run_loop_cycle(env, loop, monkeypatch, once=False, max_ticks=1, stub_heavy=True)

    for sig, lane, _status, _err in to_lift:
        assert sh.lane_muted(env.conn, lane) is None
        assert sig_row(env.conn, sig)["status"] not in MUTING_STATUSES

    for sig, lane, status, _err in to_keep:
        assert sh.lane_muted(env.conn, lane) == sig
        assert sig_row(env.conn, sig)["status"] == status

    evs = _unmute_events(env)
    assert {(e.get("sig"), e.get("lane")) for e in evs} == {
        (sig, lane) for sig, lane, _status, _err in to_lift
    }
    assert len(evs) == len(to_lift)

    # Second cycle is idempotent and leaves the two non-verdict pauses intact.
    _run_loop_cycle(env, loop, monkeypatch, once=False, max_ticks=1, stub_heavy=True)
    assert len(_unmute_events(env)) == len(to_lift)
    for sig, lane, status, _err in to_keep:
        assert sh.lane_muted(env.conn, lane) == sig
        assert sig_row(env.conn, sig)["status"] == status


def test_past_pause_with_shortened_error_norm_is_lifted_from_newest_bundle_message(
    engine_env, loop, sh, monkeypatch
):
    FakeClock(NOW).install(monkeypatch)
    env, _repo = engine_env
    sig = "ac7000000021"
    short_norm = "publikclip failed: autoclip: no action..."
    insert_signature(env.conn, sig, stage="render", lane="render", status="needs_owner", count=3, muted_at=NOW)
    _write_bundle(
        env,
        sig,
        "20261201T115000Z-render",
        message="publikclip failed: earlier unrelated timeout",
        normalized=short_norm,
        created_at=NOW - timedelta(minutes=10),
        attempt=1,
    )
    _write_bundle(
        env,
        sig,
        "20261201T120000Z-render",
        message=f"publikclip failed: {ACTION_MSG_DOT}",
        normalized=short_norm,
        created_at=NOW,
        attempt=2,
    )
    set_status(
        env.conn,
        sig,
        "needs_owner",
        error_type="RuntimeError",
        error_norm=short_norm,
        bundle_id="20261201T120000Z-render",
    )
    assert sh.lane_muted(env.conn, "render") == sig

    _run_loop_cycle(env, loop, monkeypatch, once=False, max_ticks=1, stub_heavy=True)

    assert sh.lane_muted(env.conn, "render") is None
    assert sig_row(env.conn, sig)["status"] == "verified"
    evs = _unmute_events(env)
    assert len(evs) == 1 and evs[0].get("sig") == sig and evs[0].get("lane") == "render"


def test_past_pause_stays_when_neither_shortened_error_norm_nor_newest_bundle_has_verdict(
    engine_env, loop, sh, monkeypatch
):
    FakeClock(NOW).install(monkeypatch)
    env, _repo = engine_env
    sig = "ac7000000022"
    short_norm = "publikclip failed: render step..."
    insert_signature(env.conn, sig, stage="render", lane="render", status="needs_owner", count=3, muted_at=NOW)
    _write_bundle(
        env,
        sig,
        "20261201T120000Z-render",
        message="publikclip failed: render step crashed with ffmpeg exit code 1 during muxing",
        normalized=short_norm,
        created_at=NOW,
        attempt=1,
    )
    set_status(
        env.conn,
        sig,
        "needs_owner",
        error_type="RuntimeError",
        error_norm=short_norm,
        bundle_id="20261201T120000Z-render",
    )
    assert sh.lane_muted(env.conn, "render") == sig

    _run_loop_cycle(env, loop, monkeypatch, once=False, max_ticks=1, stub_heavy=True)

    assert sh.lane_muted(env.conn, "render") == sig
    assert sig_row(env.conn, sig)["status"] == "needs_owner"
    assert _unmute_events(env) == []


# ==========================================================================================================
# 4. Real engine crash repeated three times still pauses the render lane, and that pause stays
# ==========================================================================================================
@pytest.mark.parametrize(
    "how",
    [
        pytest.param("fault", id="exit-1-no-result"),
        pytest.param("raw:ffmpeg exited with code 1 while rendering clip 0", id="ffmpeg-crash"),
        pytest.param(
            "raw:unknown profile 'autoclip' (profile rules file is missing)",
            id="near-miss-profile-rules",
        ),
    ],
)
def test_real_engine_crash_three_times_pauses_render_lane_and_pause_stays(
    engine_env, loop, sh, pk, monkeypatch, how
):
    clock = FakeClock(NOW).install(monkeypatch)
    env, _repo = engine_env

    add_joined(env, "cr-a", score=90)
    bad, _ = add_source_file(env, "cr-a", "bad0")
    add_joined(env, "cr-b", score=80)
    good, _ = add_source_file(env, "cr-b", "good0")

    fake = pk({bad: how, good: "ok"})

    for _ in range(3):
        loop.heavy_job(env.cfg)
        clock.advance(timedelta(minutes=3))

    assert noclip(env) == {}
    assert meta_of(env, bad) is None
    assert fail_clip(env).get(f"fail:clip:{bad}") == "3"
    rows = signatures(env)
    assert len(rows) == 1
    sig = rows[0]["sig"]
    assert rows[0]["lane"] == "render" and rows[0]["count"] == 3 and rows[0]["status"] == "muted"
    assert sh.lane_muted(env.conn, "render") == sig
    assert loop.pick_heavy_job(env.conn, env.cfg, clock.now()) is None

    # Starting the bot again and running cycles keeps the render lane paused.
    clock.advance(timedelta(minutes=5))
    with monkeypatch.context() as mp:
        _run_loop_cycle(env, loop, mp, once=True, stub_heavy=False)
    with monkeypatch.context() as mp:
        _run_loop_cycle(env, loop, mp, once=False, max_ticks=2, stub_heavy=True)

    assert sh.lane_muted(env.conn, "render") == sig
    assert sig_row(env.conn, sig)["status"] == "muted"
    assert kv(env, f"clipped:{good}") is None
    assert good not in fake.calls

    # Even if that real crash pause has reached status needs_owner, loop restart keeps it paused.
    set_status(env.conn, sig, "needs_owner", muted_at=clock.now().isoformat())
    clock.advance(timedelta(minutes=5))
    with monkeypatch.context() as mp:
        _run_loop_cycle(env, loop, mp, once=True, stub_heavy=False)

    assert sh.lane_muted(env.conn, "render") == sig
    assert sig_row(env.conn, sig)["status"] == "needs_owner"
    assert kv(env, f"clipped:{good}") is None
    assert good not in fake.calls
    assert _unmute_events(env) == []


def test_four_action_verdicts_then_three_real_crashes_pause_render_and_fixer_picks_the_crash(
    fixer_world, loop, sh, capsys, monkeypatch, tmp_path
):
    clock = FakeClock(NOW).install(monkeypatch)
    fw = fixer_world()
    env = fw.env

    add_joined(env, "cr-a", score=90)
    verdict_shas = [add_source_file(env, "cr-a", f"v{i}")[0] for i in range(4)]
    crash_sha, _ = add_source_file(env, "cr-a", "crash0")
    add_joined(env, "cr-b", score=80)
    waiting_sha, _ = add_source_file(env, "cr-b", "wait0")

    behaviours = {
        verdict_shas[0]: f"raw:{ACTION_MSG_DOT}",
        verdict_shas[1]: f"raw:{ACTION_MSG_NODOT}",
        verdict_shas[2]: f"raw:{ACTION_MSG_DOT}",
        verdict_shas[3]: f"raw:{ACTION_MULTI_NODOT}",
        crash_sha: "raw:score step failed: OpenAI API returned 500",
        waiting_sha: "ok",
    }
    fake = FakePublikclip(tmp_path, behaviours, default="fault")
    _install_router(monkeypatch, [tmp_path, fw.engine_root], fake_pk=fake)

    # First 4 sources: action verdicts, no pause, no signatures.
    for _ in range(4):
        loop.heavy_job(fw.cfg)
        clock.advance(timedelta(minutes=3))
    assert set(noclip(env)) == set(verdict_shas)
    assert signatures(env) == []
    assert sh.lane_muted(fw.conn, "render") is None

    # Next 3 attempts on crash_sha: real engine crash pauses render.
    for _ in range(3):
        loop.heavy_job(fw.cfg)
        clock.advance(timedelta(minutes=3))

    rows = signatures(env)
    assert len(rows) == 1
    sig = rows[0]["sig"]
    assert rows[0]["lane"] == "render" and rows[0]["count"] == 3 and rows[0]["status"] == "muted"
    assert sh.lane_muted(fw.conn, "render") == sig
    assert kv(env, f"noclip:{crash_sha}") is None

    # Restarting the loop does not lift the real crash pause.
    clock.advance(timedelta(minutes=5))
    with monkeypatch.context() as mp:
        _run_loop_cycle(env, loop, mp, once=True, stub_heavy=False)
    assert sh.lane_muted(fw.conn, "render") == sig
    assert kv(env, f"clipped:{waiting_sha}") is None

    # Control: fixer watch picks up the real crash signature and runs the agent once.
    code, out, _err = run_watch_once(env, capsys, monkeypatch)
    assert code == 0 and sig in out and "no candidates" not in out
    assert len(fw.probe.agent.calls) == 1
    assert len(fw.attempts(sig)) == 1
