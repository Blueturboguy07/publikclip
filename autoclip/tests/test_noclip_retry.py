"""One retry on a new engine HEAD and 14-day janitor retention for noclip sources (ROUND-SPEC.md R4, R5).

Written strictly from ROUND-SPEC.md and existing test helpers (never reading autoclip/src).

Covers:
  R4. One retry when the engine changed:
      - eligible when retries == 0 (or legacy noclip with no meta -> retries 0, engine_head ""), engine HEAD is
        known (non-empty) and differs from meta engine_head, and campaign is workable (joined, not refused, not done);
      - clears noclip:<sha>, clipped:<sha>, fail:clip:<sha>, writes kv noclip_retry:<sha> with
        {"from_head", "to_head", "ts"}, logs one info event "noclip source retried: new engine code" carrying
        campaign id, source hash and both heads;
      - retry succeeding produces clips; retry failing stores retries == 1 and new head/counts and never retries again;
      - missing footage file is re-fetched before clipping; if fetch cannot restore it (empty or failing), ends
        spent as noclip:<sha> = "footage gone, cannot retry" with retries == 1 and is never tried again;
      - negative cases: same HEAD, unknown HEAD, retries >= 1, nospeech, unworkable campaigns (done, open,
        expired, refused, ended) never trigger a retry.
  R5. Janitor:
      - keeps footage file and clip job folder while retry is available (retries 0 or no meta) and verdict < 14 days;
      - legacy noclip with no meta gets stamped on first sweep with retries 0, engine_head "", ts = now;
      - deletes footage file and clip job folder once retry is used (retries >= 1) or verdict >= 14 days;
      - nospeech and clipped sources are still cleaned up immediately.
"""
from __future__ import annotations

import hashlib
import importlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from conftest import iso, make_campaign
from loopkit import loop_accounts, neutralize_stages, utcnow
from test_noclip_reasons import (
    DEFAULT_REASON,
    EngineRepo,
    FakeProc,
    FakePublikclip,
    SPEC_COUNTS,
    SPEC_MSG,
    SPEC_REASON,
    install_subprocess_router,
    meta_of,
)
from test_source_verdicts import (
    add_campaign,
    add_joined,
    drain,
    kv,
    kv_set,
    log_records,
    noclip,
    nospeech_keys,
    run_ticks,
    use_settings,
)

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
SECOND_REASON = "clip 0: starts_mid_sentence; clip 1: low_energy"
SECOND_MSG = f"autoclip: no clip passed the profile rules ({SECOND_REASON})."
SECOND_COUNTS = {"starts_mid_sentence": 1, "low_energy": 1}


# ----------------------------------------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------------------------------------
class HookedPublikclip(FakePublikclip):
    """FakePublikclip that invokes an optional on_call(sha, src_path) hook before returning."""

    def __init__(self, tmp_path: Path, behaviours: dict[str, str] | None, default: str, on_call=None) -> None:
        super().__init__(tmp_path, behaviours, default)
        self.on_call = on_call

    def __call__(self, cmd, *a, **k) -> FakeProc:
        argv = [str(x) for x in cmd]
        src = argv[argv.index("--jsonl") + 2]
        sha = Path(src).stem.removeprefix("autoclip-")
        if self.on_call is not None:
            self.on_call(sha, Path(src))
        self.calls.append(sha)
        return FakeProc(*self._script(sha, self.how(sha)))


def kv_own(env, key):
    """kv read on a fresh connection: safe from the heavy worker thread (sqlite connections are per thread)."""
    from autoclip import db

    conn = db.connect(env.cfg)
    try:
        return db.kv_get(conn, key)
    finally:
        conn.close()


def retry_marker_own(env, sha: str) -> dict | None:
    raw = kv_own(env, f"noclip_retry:{sha}")
    if raw is None:
        return None
    return json.loads(raw) if isinstance(raw, str) else raw


@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def janitor():
    return importlib.import_module("autoclip.janitor")


@pytest.fixture
def now():
    return utcnow()


@pytest.fixture
def engine_env(make_env, monkeypatch, public, tmp_path):
    """Real sqlite DB, real git engine repo, real clip.run, other stages neutralized."""
    import autoclip.clip as clipmod

    public.result = False
    e = make_env(loop_accounts())
    real_clip_run = clipmod.run
    neutralize_stages(monkeypatch)
    monkeypatch.setattr(clipmod, "run", real_clip_run)
    use_settings(e, top_n_campaigns=10, update_check_min=0)
    repo = EngineRepo(Path(e.cfg.publikclip_repo), ceiling=tmp_path)
    monkeypatch.setenv("PUBLIKCLIP_WORKTREE", str(repo.path))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve()))
    install_subprocess_router(monkeypatch, tmp_path, fake_pk=None)
    return e, repo


@pytest.fixture
def pk(monkeypatch, tmp_path):
    def install(behaviours: dict[str, str] | None = None, default: str = "ok", on_call=None) -> HookedPublikclip:
        fake = HookedPublikclip(tmp_path, behaviours, default, on_call=on_call)
        install_subprocess_router(monkeypatch, tmp_path, fake_pk=fake)
        return fake

    return install


def sha_of(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def add_real_source(env, cid: str, name: str, *, with_file: bool = True, size: int = 3000) -> tuple[str, Path]:
    """Insert a source row with a real 64-char sha256 and file named <sha>.mp4 under sources_dir."""
    sha = sha_of(f"{cid}/{name}")
    p = env.cfg.sources_dir / cid / f"{sha}.mp4"
    if with_file:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\x01" * size)
    env.conn.execute(
        "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
        (sha, cid, str(p), NOW.isoformat()),
    )
    env.conn.commit()
    return sha, p


def make_workdir(env, sha: str) -> Path:
    d = env.cfg.clip_jobs_dir / sha[:16]
    (d / "frames").mkdir(parents=True, exist_ok=True)
    (d / "audio.wav").write_bytes(b"\x02" * 200)
    (d / "frames" / "0001.jpg").write_bytes(b"\x03" * 300)
    return d


def seed_noclip(env, sha: str, *, reason: str = SPEC_REASON, engine_head: str | None = "a" * 40,
                ts: datetime = NOW, counts: dict | None = None, retries: int = 0, with_meta: bool = True) -> None:
    kv_set(env, f"noclip:{sha}", reason)
    if with_meta:
        kv_set(env, f"noclip_meta:{sha}", json.dumps({
            "engine_head": "" if engine_head is None else engine_head,
            "ts": ts.isoformat(),
            "counts": dict(SPEC_COUNTS if counts is None else counts),
            "retries": retries,
        }))


def retry_marker(env, sha: str) -> dict | None:
    raw = kv(env, f"noclip_retry:{sha}")
    if raw is None:
        return None
    return json.loads(raw) if isinstance(raw, str) else raw


def retry_info_logs(env) -> list[dict]:
    return [
        r for r in log_records(env)
        if r.get("level") == "info" and "noclip source retried: new engine code" in str(r.get("msg", ""))
    ]


def resolved(paths) -> set[Path]:
    return {Path(p).resolve() for p in paths}


def touched(res: dict, path: Path) -> bool:
    target = Path(path).resolve()
    for p in resolved(res["deleted"]):
        if p == target or target in p.parents or p in target.parents:
            return True
    return False


# ==========================================================================================================
# R4. One retry when the engine changed - positive flows
# ==========================================================================================================
def test_r4_engine_head_change_retries_once_and_produces_clips(engine_env, loop, pk, monkeypatch, now):
    import autoclip.fetch as fetchmod

    env, repo = engine_env
    head1 = repo.head()
    add_joined(env, "cr-a")
    sha, path = add_real_source(env, "cr-a", "ep0")

    fetch_calls: list[str] = []

    def spy_fetch(*a, **k):
        cid = a[2] if len(a) > 2 else k["campaign_id"]
        fetch_calls.append(cid)
        return []

    monkeypatch.setattr(fetchmod, "run", spy_fetch)

    # Phase 1: first rejection at head1
    observed_at_retry: list[dict] = []
    fake = pk({sha: f"raw:{SPEC_MSG}"})
    run_ticks(env, loop, now, 2)
    assert fake.calls == [sha]
    assert kv(env, f"noclip:{sha}") == SPEC_REASON
    meta1 = meta_of(env, sha)
    assert meta1 is not None, "noclip_meta:<sha> must be stored on first verdict"
    assert meta1["engine_head"] == head1
    assert meta1["retries"] == 0
    assert path.exists(), "janitor must keep the footage file while retry is available"

    # Phase 2: engine repo gets a new commit, engine now finds clips
    head2 = repo.advance("v2")
    assert head2 != head1

    def on_retry_call(call_sha: str, src_path: Path) -> None:
        observed_at_retry.append({
            "sha": call_sha,
            "exists": src_path.exists(),
            "noclip": kv_own(env, f"noclip:{call_sha}"),
            "retry": retry_marker_own(env, call_sha),
        })

    fake.behaviours[sha] = "ok"
    fake.on_call = on_retry_call
    run_ticks(env, loop, now + timedelta(hours=1), 3)

    assert fake.calls == [sha, sha], f"source must be retried once on new engine HEAD, got {fake.calls}"
    assert fetch_calls == [], "footage file was still on disk, so no re-fetch should run"
    assert len(observed_at_retry) == 1
    assert observed_at_retry[0]["exists"] is True
    assert observed_at_retry[0]["noclip"] is None
    rm = observed_at_retry[0]["retry"]
    assert rm is not None, "noclip_retry:<sha> must be written when giving the source back"
    assert rm["from_head"] == head1 and rm["to_head"] == head2
    assert datetime.fromisoformat(rm["ts"]).tzinfo is not None

    clips = env.rows("SELECT id FROM clips WHERE source_sha256=?", (sha,))
    assert len(clips) == 2, "retry must produce clips"
    assert kv(env, f"noclip:{sha}") is None

    logs = retry_info_logs(env)
    assert len(logs) == 1, f"expected one retry info log, got {logs}"
    blob = json.dumps(logs[0])
    for needle in ("cr-a", sha, head1, head2):
        assert needle in blob, f"{needle!r} missing from retry log {logs[0]}"


def test_r4_giving_back_clears_noclip_clipped_and_fail_clip_markers(engine_env, loop, pk, now):
    env, repo = engine_env
    head1 = repo.head()
    add_joined(env, "cr-a")
    sha, _path = add_real_source(env, "cr-a", "ep0")

    # Pre-seed verdict at head1 plus stale clipped and fail:clip markers
    seed_noclip(env, sha, engine_head=head1, ts=now - timedelta(hours=2), retries=0)
    kv_set(env, f"clipped:{sha}", "0")
    kv_set(env, f"fail:clip:{sha}", "2")

    head2 = repo.advance("v2")
    snapshots: list[dict] = []

    def inspect_before_clip(call_sha: str, _src_path: Path) -> None:
        snapshots.append({
            "noclip": kv_own(env, f"noclip:{call_sha}"),
            "clipped": kv_own(env, f"clipped:{call_sha}"),
            "fail_clip": kv_own(env, f"fail:clip:{call_sha}"),
            "retry": retry_marker_own(env, call_sha),
        })

    fake = pk({sha: "ok"}, on_call=inspect_before_clip)
    run_ticks(env, loop, now, 3)

    assert fake.calls == [sha]
    assert len(snapshots) == 1
    snap = snapshots[0]
    assert snap["noclip"] is None, "noclip:<sha> must be cleared when giving the source back"
    assert snap["clipped"] is None, "clipped:<sha> must be cleared when giving the source back"
    assert snap["fail_clip"] is None, "fail:clip:<sha> must be cleared when giving the source back"
    assert snap["retry"] is not None
    assert snap["retry"]["from_head"] == head1 and snap["retry"]["to_head"] == head2
    assert datetime.fromisoformat(snap["retry"]["ts"]).tzinfo is not None


def test_r4_retry_that_fails_again_stores_retries_1_and_never_retries_on_head3(engine_env, loop, pk, now):
    env, repo = engine_env
    head1 = repo.head()
    add_joined(env, "cr-a")
    sha, _path = add_real_source(env, "cr-a", "ep0")

    # First verdict at head1
    fake = pk({sha: f"raw:{SPEC_MSG}"})
    run_ticks(env, loop, now, 2)
    assert fake.calls == [sha]
    meta1 = meta_of(env, sha)
    assert meta1 is not None, "noclip_meta:<sha> must be stored on first verdict"
    assert meta1["retries"] == 0

    # Advance to head2 -> retried once, fails again with a different reason
    head2 = repo.advance("v2")
    fake.behaviours[sha] = f"raw:{SECOND_MSG}"
    run_ticks(env, loop, now + timedelta(hours=1), 3)

    assert fake.calls == [sha, sha]
    assert kv(env, f"noclip:{sha}") == SECOND_REASON
    meta2 = meta_of(env, sha)
    assert meta2 is not None
    assert meta2["engine_head"] == head2
    assert meta2["counts"] == SECOND_COUNTS
    assert meta2["retries"] == 1
    assert len(retry_info_logs(env)) == 1

    # Advance to head3 -> retry is already spent, must NEVER retry again
    head3 = repo.advance("v3")
    assert head3 != head2
    fake.behaviours[sha] = "ok"
    run_ticks(env, loop, now + timedelta(hours=2), 4)

    assert fake.calls == [sha, sha], "a source with retries >= 1 must never be given back again"
    assert kv(env, f"noclip:{sha}") == SECOND_REASON
    assert meta_of(env, sha)["retries"] == 1
    assert len(retry_info_logs(env)) == 1


def test_r4_legacy_verdict_without_meta_retries_once_when_head_is_known(engine_env, loop, pk, now):
    env, repo = engine_env
    head1 = repo.head()
    add_joined(env, "cr-a")
    sha, _path = add_real_source(env, "cr-a", "ep-legacy")

    # Legacy verdict written before noclip_meta existed
    seed_noclip(env, sha, reason=DEFAULT_REASON, with_meta=False)
    assert meta_of(env, sha) is None

    observed: list[dict] = []

    def on_call(call_sha: str, _src: Path) -> None:
        observed.append({"retry": retry_marker_own(env, call_sha)})

    fake = pk({sha: f"raw:{SECOND_MSG}"}, on_call=on_call)
    run_ticks(env, loop, now, 3)

    assert fake.calls == [sha], "legacy verdict (no meta) counts as retries 0, engine_head '' and must retry once"
    assert len(observed) == 1 and observed[0]["retry"] is not None
    assert observed[0]["retry"]["from_head"] == ""
    assert observed[0]["retry"]["to_head"] == head1

    meta = meta_of(env, sha)
    assert meta is not None and meta["retries"] == 1 and meta["engine_head"] == head1
    assert meta["counts"] == SECOND_COUNTS
    logs = retry_info_logs(env)
    assert len(logs) == 1 and "cr-a" in json.dumps(logs[0]) and sha in json.dumps(logs[0]) and head1 in json.dumps(logs[0])

    # Advancing to head2 must NOT retry the spent legacy source a second time
    repo.advance("v2")
    fake.behaviours[sha] = "ok"
    run_ticks(env, loop, now + timedelta(hours=1), 3)
    assert fake.calls == [sha]


def test_r4_missing_footage_file_is_refetched_before_retry_clip(engine_env, loop, pk, monkeypatch, now):
    import autoclip.fetch as fetchmod
    from autoclip.types import Source

    env, repo = engine_env
    head1 = repo.head()
    add_joined(env, "cr-a")
    sha, path = add_real_source(env, "cr-a", "ep-gone")
    seed_noclip(env, sha, engine_head=head1, ts=now - timedelta(hours=3), retries=0)

    # Simulate footage deleted from disk before engine updated
    path.unlink()
    assert not path.exists()

    head2 = repo.advance("v2")
    events: list[tuple] = []

    def restore_fetch(*a, **k):
        cid = a[2] if len(a) > 2 else k["campaign_id"]
        events.append(("fetch", cid))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x01" * 3000)
        env.conn.execute(
            "INSERT OR REPLACE INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
            (sha, cid, str(path), now.isoformat()),
        )
        env.conn.commit()
        return [Source(campaign_id=cid, path=str(path), sha256=sha)]

    monkeypatch.setattr(fetchmod, "run", restore_fetch)

    def on_clip(call_sha: str, src_path: Path) -> None:
        events.append(("clip", call_sha, src_path.exists()))

    fake = pk({sha: "ok"}, on_call=on_clip)
    run_ticks(env, loop, now, 6)

    assert ("fetch", "cr-a") in events, f"expected fetch before clip when file is missing, got {events}"
    assert ("clip", sha, True) in events, f"expected clip to run with restored file on disk, got {events}"
    assert events.index(("fetch", "cr-a")) < events.index(("clip", sha, True))
    assert fake.calls == [sha]
    assert len(env.rows("SELECT id FROM clips WHERE source_sha256=?", (sha,))) == 2
    logs = retry_info_logs(env)
    assert len(logs) == 1 and head2 in json.dumps(logs[0])


def test_r4_missing_footage_when_fetch_returns_empty_ends_spent_as_footage_gone(engine_env, loop, pk, monkeypatch, now):
    import autoclip.fetch as fetchmod

    env, repo = engine_env
    head1 = repo.head()
    add_joined(env, "cr-a")
    sha, path = add_real_source(env, "cr-a", "ep-lost")
    seed_noclip(env, sha, engine_head=head1, ts=now - timedelta(hours=3), retries=0)
    path.unlink()
    assert not path.exists()

    repo.advance("v2")
    fetch_calls: list[str] = []

    def empty_fetch(*a, **k):
        cid = a[2] if len(a) > 2 else k["campaign_id"]
        fetch_calls.append(cid)
        return []

    monkeypatch.setattr(fetchmod, "run", empty_fetch)
    fake = pk({sha: "ok"})

    run_ticks(env, loop, now, 10)

    assert len(fetch_calls) >= 1, "fetch must be attempted to bring the missing footage back"
    assert fake.calls == [], "clip engine must not be called when the footage file could not be restored"
    assert kv(env, f"noclip:{sha}") == "footage gone, cannot retry"
    meta = meta_of(env, sha)
    assert meta is not None and meta["retries"] == 1

    # Advancing HEAD again must NOT try this source again
    calls_before = len(fetch_calls)
    repo.advance("v3")
    run_ticks(env, loop, now + timedelta(hours=1), 5)
    assert len(fetch_calls) == calls_before
    assert fake.calls == []
    assert kv(env, f"noclip:{sha}") == "footage gone, cannot retry"
    assert meta_of(env, sha)["retries"] == 1


def test_r4_missing_footage_when_fetch_raises_ends_spent_as_footage_gone(engine_env, loop, pk, monkeypatch, now):
    import autoclip.fetch as fetchmod

    env, repo = engine_env
    head1 = repo.head()
    add_joined(env, "cr-a")
    sha, path = add_real_source(env, "cr-a", "ep-404")
    seed_noclip(env, sha, engine_head=head1, ts=now - timedelta(hours=3), retries=0)
    path.unlink()
    assert not path.exists()

    repo.advance("v2")
    fetch_calls: list[str] = []

    def failing_fetch(*a, **k):
        cid = a[2] if len(a) > 2 else k["campaign_id"]
        fetch_calls.append(cid)
        raise RuntimeError("download failed: 404 Not Found")

    monkeypatch.setattr(fetchmod, "run", failing_fetch)
    fake = pk({sha: "ok"})

    # Enough ticks for normal fetch failure rules (e.g. MAX_FAILS retries) to exhaust
    run_ticks(env, loop, now, 10)

    assert len(fetch_calls) >= 1
    assert fake.calls == []
    assert kv(env, f"noclip:{sha}") == "footage gone, cannot retry"
    meta = meta_of(env, sha)
    assert meta is not None and meta["retries"] == 1

    # Advancing HEAD again must NOT retry
    calls_before = len(fetch_calls)
    repo.advance("v3")
    run_ticks(env, loop, now + timedelta(hours=1), 5)
    assert len(fetch_calls) == calls_before
    assert fake.calls == []
    assert kv(env, f"noclip:{sha}") == "footage gone, cannot retry"


def test_r4_mixed_campaign_only_retries_eligible_noclip_source(engine_env, loop, pk, now):
    env, repo = engine_env
    head1 = repo.head()
    add_joined(env, "cr-a")
    sha_eligible, _ = add_real_source(env, "cr-a", "ep-eligible")
    sha_spent, _ = add_real_source(env, "cr-a", "ep-spent")
    sha_nospeech, _ = add_real_source(env, "cr-a", "ep-nospeech")

    seed_noclip(env, sha_eligible, engine_head=head1, ts=now - timedelta(hours=2), retries=0)
    seed_noclip(env, sha_spent, engine_head=head1, ts=now - timedelta(hours=2), retries=1)
    kv_set(env, f"nospeech:{sha_nospeech}", "1")

    repo.advance("v2")
    fake = pk(default="ok")
    run_ticks(env, loop, now, 4)

    assert fake.calls == [sha_eligible]
    assert kv(env, f"noclip:{sha_spent}") == SPEC_REASON
    assert sha_nospeech in nospeech_keys(env)
    assert len(retry_info_logs(env)) == 1


# ==========================================================================================================
# R4. Negative / control cases (must NEVER trigger a retry)
# ==========================================================================================================
def test_r4_same_engine_head_never_triggers_retry(engine_env, loop, pk, now):
    """Control: same HEAD as the verdict never retries."""
    env, repo = engine_env
    head1 = repo.head()
    add_joined(env, "cr-a")
    sha, _path = add_real_source(env, "cr-a", "ep0")
    seed_noclip(env, sha, engine_head=head1, ts=now - timedelta(hours=1), retries=0)

    fake = pk({sha: "ok"})
    run_ticks(env, loop, now, 4)

    assert fake.calls == []
    assert kv(env, f"noclip:{sha}") == SPEC_REASON
    assert retry_marker(env, sha) is None
    assert retry_info_logs(env) == []


@pytest.mark.parametrize("with_meta", [True, False], ids=["with-meta", "legacy-no-meta"])
def test_r4_unknown_engine_head_never_triggers_retry(engine_env, loop, pk, monkeypatch, tmp_path, now, with_meta):
    """Control: when the engine repo's current HEAD is unknown (''), nothing is retried."""
    from autoclip import config

    env, _repo = engine_env
    nogit = tmp_path / "publikclip-nogit"
    (nogit / "pipeline" / "publikclip_pipeline" / "autoclip_profile").mkdir(parents=True)
    monkeypatch.setenv("PUBLIKCLIP_REPO", str(nogit))
    monkeypatch.setenv("PUBLIKCLIP_WORKTREE", str(nogit))
    env.cfg = config.load()

    add_joined(env, "cr-a")
    sha, _path = add_real_source(env, "cr-a", "ep0")
    seed_noclip(env, sha, engine_head="a" * 40, ts=now - timedelta(hours=1), retries=0, with_meta=with_meta)

    fake = pk({sha: "ok"})
    run_ticks(env, loop, now, 4)

    assert fake.calls == []
    assert kv(env, f"noclip:{sha}") == SPEC_REASON
    assert retry_marker(env, sha) is None
    assert retry_info_logs(env) == []


@pytest.mark.parametrize("retries", [1, 2])
def test_r4_used_retry_never_retries_regardless_of_head(engine_env, loop, pk, now, retries):
    """Control: retries >= 1 is never given back even when engine HEAD changes."""
    env, repo = engine_env
    head1 = repo.head()
    add_joined(env, "cr-a")
    sha, _path = add_real_source(env, "cr-a", "ep0")
    seed_noclip(env, sha, engine_head=head1, ts=now - timedelta(hours=1), retries=retries)

    repo.advance("v2")
    fake = pk({sha: "ok"})
    run_ticks(env, loop, now, 4)

    assert fake.calls == []
    assert kv(env, f"noclip:{sha}") == SPEC_REASON
    assert retry_marker(env, sha) is None
    assert retry_info_logs(env) == []


def test_r4_nospeech_verdict_is_never_retried_when_head_changes(engine_env, loop, pk, now):
    """Control: nospeech verdicts are never retried on an engine update."""
    env, repo = engine_env
    add_joined(env, "cr-a")
    sha, _path = add_real_source(env, "cr-a", "ep-silent")
    kv_set(env, f"nospeech:{sha}", "1")

    repo.advance("v2")
    fake = pk({sha: "ok"})
    run_ticks(env, loop, now, 4)

    assert fake.calls == []
    assert sha in nospeech_keys(env)
    assert retry_marker(env, sha) is None
    assert retry_info_logs(env) == []


@pytest.mark.parametrize("case", [
    "done",
    "open",
    "expired",
    "refused_account_age",
    "refused_sound_text",
    "refused_sound_flag",
    "refused_music",
    "ended",
])
def test_r4_unworkable_campaigns_are_never_retried(engine_env, loop, pk, now, case):
    """Control: only workable campaigns (joined, not refused, not done) get noclip retries."""
    from autoclip import db

    env, repo = engine_env
    head1 = repo.head()
    cid = f"cr-{case}"

    status = "joined"
    over: dict = {}
    if case in ("done", "open", "expired"):
        status = case
    elif case == "refused_account_age":
        over["brief_text"] = "Clip the podcast episode. Account must be at least 30 days old."
    elif case == "refused_sound_text":
        over["brief_text"] = "Clip the podcast episode. Official sound at 100% volume."
    elif case == "refused_music":
        over["kind"] = "music"
    elif case == "ended":
        over["ends_at"] = "2026-11-01T00:00:00+00:00"

    c = make_campaign(id=cid, source="contentrewards", url=f"https://www.contentrewards.example/c/{cid}", **over)
    env.seed.campaign(c)
    env.conn.execute("UPDATE campaigns SET status=?, score=80.0 WHERE id=?", (status, cid))
    env.conn.commit()
    if case == "refused_sound_flag":
        kv_set(env, f"requires_sound:{cid}", iso(now - timedelta(hours=1)))
    if case.startswith("refused_"):
        assert loop.campaign_block(env.conn, db.get_campaign(env.conn, cid), now) is not None

    sha, _path = add_real_source(env, cid, "ep0")
    seed_noclip(env, sha, engine_head=head1, ts=now - timedelta(hours=1), retries=0)

    repo.advance("v2")
    fake = pk({sha: "ok"})
    run_ticks(env, loop, now, 4)

    assert fake.calls == [], f"{case}: unworkable campaign must never retry"
    assert kv(env, f"noclip:{sha}") == SPEC_REASON
    assert retry_marker(env, sha) is None
    assert retry_info_logs(env) == []


# ==========================================================================================================
# R5. Janitor
# ==========================================================================================================
@pytest.mark.parametrize("age", [
    pytest.param(timedelta(hours=1), id="1-hour-old"),
    pytest.param(timedelta(days=1), id="1-day-old"),
    pytest.param(timedelta(days=13, hours=23), id="13d-23h-old"),
])
def test_r5_janitor_keeps_footage_and_clip_job_folder_while_retry_available_and_under_14_days(
    janitor, engine_env, age
):
    env, repo = engine_env
    add_joined(env, "cr-a")
    sha, src = add_real_source(env, "cr-a", "ep-keep")
    work = make_workdir(env, sha)
    seed_noclip(env, sha, engine_head=repo.head(), ts=NOW - age, retries=0)

    res = janitor.sweep(env.conn, env.cfg, now=NOW)

    assert res["errors"] == []
    assert src.exists(), "footage file must be kept while retry is available and verdict < 14 days"
    assert work.exists() and (work / "frames" / "0001.jpg").exists(), "clip job folder must be kept too"
    assert not touched(res, src)
    assert not touched(res, work)


@pytest.mark.parametrize("age", [
    pytest.param(timedelta(days=14), id="exactly-14-days"),
    pytest.param(timedelta(days=15), id="15-days-old"),
])
def test_r5_janitor_deletes_footage_and_clip_job_folder_at_14_days_and_older(janitor, engine_env, age):
    env, repo = engine_env
    add_joined(env, "cr-a")
    sha, src = add_real_source(env, "cr-a", "ep-old")
    work = make_workdir(env, sha)
    seed_noclip(env, sha, engine_head=repo.head(), ts=NOW - age, retries=0)

    res = janitor.sweep(env.conn, env.cfg, now=NOW)

    assert res["errors"] == []
    assert not src.exists(), "footage file must be deleted once verdict is 14 days old"
    assert not work.exists(), "clip job folder must be deleted once verdict is 14 days old"
    assert touched(res, src) and touched(res, work)
    assert [r[0] for r in env.rows("SELECT sha256 FROM sources")] == [sha], "sources row must stay"


@pytest.mark.parametrize("retries", [1, 2])
def test_r5_janitor_deletes_footage_and_clip_job_folder_immediately_once_retry_is_used(janitor, engine_env, retries):
    env, repo = engine_env
    add_joined(env, "cr-a")
    sha, src = add_real_source(env, "cr-a", "ep-spent")
    work = make_workdir(env, sha)
    seed_noclip(env, sha, engine_head=repo.head(), ts=NOW - timedelta(hours=1), retries=retries)

    res = janitor.sweep(env.conn, env.cfg, now=NOW)

    assert res["errors"] == []
    assert not src.exists(), "footage file must be cleaned up immediately once retry is used"
    assert not work.exists(), "clip job folder must be cleaned up immediately once retry is used"
    assert touched(res, src) and touched(res, work)
    assert [r[0] for r in env.rows("SELECT sha256 FROM sources")] == [sha]


def test_r5_janitor_legacy_noclip_without_meta_gets_stamped_now_kept_then_deleted_at_14_days(janitor, engine_env):
    env, _repo = engine_env
    add_joined(env, "cr-a")
    sha, src = add_real_source(env, "cr-a", "ep-legacy")
    work = make_workdir(env, sha)
    seed_noclip(env, sha, reason=DEFAULT_REASON, with_meta=False)
    assert meta_of(env, sha) is None

    # First sweep at NOW: keep files and write meta with retries 0, engine_head "", ts = NOW
    res1 = janitor.sweep(env.conn, env.cfg, now=NOW)
    assert res1["errors"] == []
    assert src.exists() and work.exists()
    meta = meta_of(env, sha)
    assert meta is not None, "janitor must stamp noclip_meta when seeing a legacy noclip verdict"
    assert meta["retries"] == 0
    assert meta["engine_head"] == ""
    assert datetime.fromisoformat(meta["ts"]) == NOW

    # 13 days later: still kept and original ts is preserved
    res2 = janitor.sweep(env.conn, env.cfg, now=NOW + timedelta(days=13))
    assert res2["errors"] == []
    assert src.exists() and work.exists()
    assert datetime.fromisoformat(meta_of(env, sha)["ts"]) == NOW

    # 14 days later: now spent, both footage and clip job folder are deleted
    res3 = janitor.sweep(env.conn, env.cfg, now=NOW + timedelta(days=14))
    assert res3["errors"] == []
    assert not src.exists() and not work.exists()
    assert touched(res3, src) and touched(res3, work)
    assert [r[0] for r in env.rows("SELECT sha256 FROM sources")] == [sha]


def test_r5_janitor_dry_run_keeps_spent_noclip_files(janitor, engine_env):
    """Control: dry_run leaves spent noclip footage and work dirs untouched."""
    env, repo = engine_env
    add_joined(env, "cr-a")
    sha_used, src_used = add_real_source(env, "cr-a", "ep-used")
    work_used = make_workdir(env, sha_used)
    seed_noclip(env, sha_used, engine_head=repo.head(), ts=NOW - timedelta(hours=1), retries=1)

    sha_old, src_old = add_real_source(env, "cr-a", "ep-old")
    work_old = make_workdir(env, sha_old)
    seed_noclip(env, sha_old, engine_head=repo.head(), ts=NOW - timedelta(days=15), retries=0)

    res = janitor.sweep(env.conn, env.cfg, now=NOW, dry_run=True)
    assert res["errors"] == []
    assert src_used.exists() and work_used.exists()
    assert src_old.exists() and work_old.exists()


def test_r5_control_nospeech_source_and_work_dir_are_still_cleaned_up_immediately(janitor, engine_env):
    """Control: nospeech sources are cleaned up immediately as today."""
    env, _repo = engine_env
    add_joined(env, "cr-a")
    sha, src = add_real_source(env, "cr-a", "ep-silent")
    work = make_workdir(env, sha)
    kv_set(env, f"nospeech:{sha}", "1")

    res = janitor.sweep(env.conn, env.cfg, now=NOW)

    assert res["errors"] == []
    assert not src.exists() and not work.exists()
    assert [r[0] for r in env.rows("SELECT sha256 FROM sources")] == [sha]


def test_r5_control_clipped_source_and_work_dir_are_still_cleaned_up_immediately(janitor, engine_env):
    """Control: a source that produced clips is cleaned up immediately as today."""
    env, _repo = engine_env
    add_joined(env, "cr-a")
    sha, src = add_real_source(env, "cr-a", "ep-clipped")
    work = make_workdir(env, sha)
    clip_path = env.cfg.clips_dir / "cr-a" / "c1.mp4"
    clip_path.parent.mkdir(parents=True, exist_ok=True)
    clip_path.write_bytes(b"\x01" * 1000)
    env.conn.execute(
        "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        ("clip-1", "cr-a", sha, str(clip_path), "{}", 80.0, "ready", NOW.isoformat()),
    )
    env.conn.commit()

    res = janitor.sweep(env.conn, env.cfg, now=NOW)

    assert res["errors"] == []
    assert not src.exists() and not work.exists()
    assert clip_path.exists()


def test_r5_loop_and_janitor_end_to_end_keep_until_retry_spent(janitor, engine_env, loop, pk, now):
    env, repo = engine_env
    add_joined(env, "cr-a")
    sha, src = add_real_source(env, "cr-a", "ep-lifecycle")
    work = make_workdir(env, sha)

    # Initial rejection at head1
    fake = pk({sha: f"raw:{SPEC_MSG}"})
    run_ticks(env, loop, now, 2)
    assert fake.calls == [sha]

    # Sweep 1 day later: retry still available, keep footage and clip job folder
    janitor.sweep(env.conn, env.cfg, now=now + timedelta(days=1))
    assert src.exists() and work.exists()

    # Engine changes, retry runs on kept file and fails again -> retries becomes 1
    repo.advance("v2")
    fake.behaviours[sha] = f"raw:{SECOND_MSG}"
    run_ticks(env, loop, now + timedelta(days=2), 3)
    assert fake.calls == [sha, sha]
    assert meta_of(env, sha)["retries"] == 1

    # Sweep after spent retry: footage and clip job folder are now cleaned up
    janitor.sweep(env.conn, env.cfg, now=now + timedelta(days=2, hours=1))
    assert not src.exists() and not work.exists()


def test_r4_follower_minimum_refuses_only_accounts_below_it_not_the_campaign(engine_env, loop, now):
    """CR12: a follower minimum does not refuse the campaign and instead filters per account."""
    from autoclip import compliance, db, requirements

    env, _repo = engine_env
    c = make_campaign(
        id="cr-foll-1k",
        source="contentrewards",
        url="https://www.contentrewards.example/c/cr-foll-1k",
        brief_text="Clip the podcast episode. Minimum 1,000 followers.",
    )
    env.seed.campaign(c)
    env.conn.execute("UPDATE campaigns SET status='joined', score=80.0 WHERE id=?", ("cr-foll-1k",))
    env.conn.commit()
    stored = db.get_campaign(env.conn, "cr-foll-1k")
    assert requirements.follower_floor(stored.brief_text) == 1000
    assert loop.campaign_block(env.conn, stored, now) is None
    acct = env.cfg.accounts[0]
    assert "min_followers_unmet:999<1000" in compliance.check_campaign_for_account(stored, acct, follower_count=999)
    assert not any(
        r.startswith("min_followers_unmet:")
        for r in compliance.check_campaign_for_account(stored, acct, follower_count=1000)
    )
