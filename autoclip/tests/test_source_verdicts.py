"""Source verdicts: footage the profile rules reject must not look like a code fault (spec only).

Real incident: three footage files of one campaign each made the publikclip subprocess fail with
"publikclip failed: autoclip: no clip passed the profile rules (clip 0: originality_two_layer_share)". The loop
treated it as a code fault: self-heal counted three identical failures and muted rendering for every campaign,
and because that campaign never got a clip, the join gate blocked all new joins.

Spec:
  1. autoclip.clip.SourceVerdict(RuntimeError) is a base class of the existing NoSpeech and of a new NoUsableClip.
     NoUsableClip is raised when the publikclip error contains "no clip passed the profile rules" or
     "no music clip passed the profile rules".
  2. On NoUsableClip the loop sets kv noclip:<sha256> to the reason (the text in parentheses when present), logs a
     warn, does NOT increment fail:clip, does NOT feed self-heal (no lane mute however many sources hit it), and
     moves on to the next source.
  3. A joined campaign whose every source has a verdict (kv nospeech:<sha> or noclip:<sha>) and that has zero clips
     no longer counts as pending for the join gate (still within the daily join budget).
  4. The owner is told once per such campaign (kv guard noclip_notified:<campaign_id>) with
     "campaign <id> (<title>): no footage produced a usable clip (<reason>); skipped". The nospeech notice is unchanged.
  5. autoclip.janitor.sweep(conn, cfg) also deletes a source file whose kv noclip:<sha> is set.

Only the outside world is faked: the publikclip subprocess (subprocess.Popen, so clip._run_pipeline classifies the
error text for real), the join and fetch boundaries. pick_heavy_job, heavy_job, pending_joined, self-heal, the
database and the janitor all run for real.
"""
from __future__ import annotations

import importlib
import json
import re
import shutil
import subprocess
import zlib
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import make_campaign
from loopkit import loop_accounts, neutralize_stages, utcnow  # utcnow also installs the fixed midday clock

REASON = "clip 0: originality_two_layer_share"
OTHER_REASON = "clip 1: caption_density"
PROFILE = f"profile:{REASON}"
NOTICE = "no footage produced a usable clip"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


# ----------------------------------------------------------------------------------------------------------
# the fake publikclip subprocess
# ----------------------------------------------------------------------------------------------------------
class FakeProc:
    def __init__(self, lines: list[str], code: int) -> None:
        self.stdout = iter(line + "\n" for line in lines)
        self._code = code

    def wait(self, timeout=None) -> int:
        return self._code

    def kill(self) -> None:
        pass


class FakePublikclip:
    """Stands in for `uv run publikclip --jsonl run <source> ...`: prints the jsonl events the real one prints.

    Behaviour per source sha (the file name of the source):
      "ok"                  two clips rendered, result ok
      "profile:<reason>"    result error "autoclip: no clip passed the profile rules (<reason>)", exit 1
      "music:<reason>"      result error "autoclip: no music clip passed the profile rules (<reason>)", exit 1
      "bare"                same as profile but without the parenthesised reason
      "nospeech"            result error "No speech was found in the audio ...", exit 1
      "fault"               job event, then exit 1 with no result at all ("publikclip failed: exit 1")
      "error:<text>"        result error <text>, exit 1
    """

    def __init__(self, tmp_path: Path, behaviours: dict | None, default: str) -> None:
        self.jobs = tmp_path / "pk-jobs"
        self.behaviours = behaviours or {}
        self.default = default
        self.calls: list[str] = []

    def how(self, sha: str) -> str:
        return self.behaviours.get(sha, self.default)

    def __call__(self, cmd, *a, **k) -> FakeProc:
        src = cmd[cmd.index("--jsonl") + 2]
        sha = Path(src).stem.removeprefix("autoclip-")
        self.calls.append(sha)
        return FakeProc(*self._script(sha, self.how(sha)))

    def _script(self, sha: str, how: str) -> tuple[list[str], int]:
        job = self.jobs / sha
        job.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"event": "job", "dir": str(job)}), "plain progress text that is not json",
                 json.dumps({"event": "progress", "stage": "transcribe", "message": "done"})]
        if how == "ok":
            base = zlib.crc32(sha.encode()) % 5000
            outputs = []
            for i in range(2):
                mp4 = job / f"clip{i}.mp4"
                mp4.write_bytes(b"not really a video")
                outputs.append({"clip": i, "path": str(mp4), "duration": 32.0, "score": 80.0 - i,
                                "best_platform": "instagram", "originality": ["context_card"],
                                "caption_preset": "bold", "card_style": "a", "phash": f"ph-{sha}-{i}",
                                "segments": [{"start": base + 40.0 * i, "end": base + 40.0 * i + 32.0}]})
            (job / "render.json").write_text(json.dumps({"outputs": outputs}))
            (job / "score.json").write_text(json.dumps(
                {"clips": [{"summary": "He quit a six figure job for this one idea"}] * 2}))
            lines.append(json.dumps({"event": "result", "ok": True}))
            return lines, 0
        if how == "fault":
            return lines, 1
        if how.startswith("profile:"):
            err = f"autoclip: no clip passed the profile rules ({how.split(':', 1)[1]})"
        elif how.startswith("music:"):
            err = f"autoclip: no music clip passed the profile rules ({how.split(':', 1)[1]})"
        elif how == "bare":
            err = "autoclip: no clip passed the profile rules"
        elif how == "nospeech":
            err = "No speech was found in the audio track of the source"
        elif how.startswith("error:"):
            err = how.split(":", 1)[1]
        else:
            raise AssertionError(f"unknown fake behaviour {how!r}")
        lines.append(json.dumps({"event": "result", "ok": False, "error": err}))
        return lines, 1


# ----------------------------------------------------------------------------------------------------------
# fixtures and helpers
# ----------------------------------------------------------------------------------------------------------
@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def now():
    return utcnow()


@pytest.fixture(autouse=True)
def _plenty_of_disk(monkeypatch):
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: usage(2000 * 10**9, 0, 1500 * 10**9))


def use_settings(env, **settings) -> None:
    """Rewrite accounts.yaml with a `settings:` block and reload the config (the real way a setting is set)."""
    from autoclip import config

    path = env.home / "accounts.yaml"
    data = json.loads(path.read_text())
    assert "accounts" in data, "make_env layout changed"
    settings.setdefault("research", {"enabled": False})
    data["settings"] = dict(settings)
    path.write_text(json.dumps(data, indent=2))
    env.cfg = config.load()


@pytest.fixture
def env(make_env, monkeypatch, public, tmp_path):
    import autoclip.clip as clipmod

    public.result = False
    e = make_env(loop_accounts())
    real_clip_run = clipmod.run
    neutralize_stages(monkeypatch)  # scout, fetch, track become no-ops ...
    monkeypatch.setattr(clipmod, "run", real_clip_run)  # ... but the real clip stage runs, over the fake subprocess
    use_settings(e, top_n_campaigns=10)
    wt = tmp_path / "publikclip-worktree"
    (wt / "pipeline" / "publikclip_pipeline" / "autoclip_profile").mkdir(parents=True)
    monkeypatch.setenv("PUBLIKCLIP_WORKTREE", str(wt))
    return e


@pytest.fixture
def pk(monkeypatch, tmp_path):
    """install(behaviours=None, default="ok") puts the fake publikclip in place of the subprocess."""

    def install(behaviours: dict | None = None, default: str = "ok") -> FakePublikclip:
        fake = FakePublikclip(tmp_path, behaviours, default)
        monkeypatch.setattr(subprocess, "Popen", fake)
        return fake

    return install


def add_campaign(env, cid, score, status="open", title=None):
    over = {"title": title} if title else {}
    c = make_campaign(id=cid, source="contentrewards", url=f"https://www.contentrewards.example/c/{cid}", **over)
    env.seed.campaign(c)
    env.conn.execute("UPDATE campaigns SET status=?, score=? WHERE id=?", (status, score, cid))
    env.conn.commit()
    return c


def add_joined(env, cid, score=50.0, title=None):
    return add_campaign(env, cid, score, status="joined", title=title)


def add_sources(env, cid, n=1):
    shas = []
    for i in range(n):
        sha = f"{cid}-src{i}"
        env.conn.execute("INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                         (sha, cid, f"/tmp/autoclip-{sha}.mp4", "2026-12-01T00:00:00+00:00"))
        shas.append(sha)
    env.conn.commit()
    return shas


def add_source_file(env, cid, name, size=3000):
    """A source row with a real file under the sources folder."""
    sha = f"{cid}-{name}"
    p = env.cfg.sources_dir / cid / f"{sha}.mp4"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x01" * size)
    env.conn.execute("INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
                     (sha, cid, str(p), NOW.isoformat()))
    env.conn.commit()
    return sha, p


def kv(env, key):
    from autoclip import db

    return db.kv_get(env.conn, key)


def kv_set(env, key, value):
    from autoclip import db

    db.kv_set(env.conn, key, value)


def kv_rows(env, like):
    return {r[0]: r[1] for r in env.rows("SELECT key, value FROM kv WHERE key LIKE ?", (like,))}


def fail_clip(env):
    return kv_rows(env, "fail:clip:%")


def noclip(env):
    return {k.split(":", 1)[1]: v for k, v in kv_rows(env, "noclip:%").items()}


def nospeech_keys(env):
    return {k.split(":", 1)[1] for k in kv_rows(env, "nospeech:%")}


def signatures(env):
    return [dict(r) for r in env.conn.execute("SELECT * FROM fix_signatures ORDER BY first_seen")]


def render_muted(env, sh):
    return sh.lane_muted(env.conn, "render")


def job_cid(job):
    payload = job[1]
    items = payload if isinstance(payload, (tuple, list)) else [payload]
    for it in items:
        if isinstance(it, str):
            return it
        if hasattr(it, "campaign_id"):
            return it.campaign_id
        if hasattr(it, "id"):
            return it.id
    return None


def job_sha(job):
    return job[1][0].sha256


def seed_joins(env, now, n):
    from autoclip.post import pacing

    days = {now.astimezone(timezone.utc).date().isoformat(), now.astimezone(pacing.zone(env.cfg)).date().isoformat()}
    for d in days:
        kv_set(env, f"joins:{d}", n)


def joins_total(env):
    rows = env.rows("SELECT key, value FROM kv WHERE key LIKE 'joins:%'")
    assert len(rows) <= 1, f"one budget key per day expected, got {rows}"
    return int(rows[0][1]) if rows else 0


def install_join(monkeypatch):
    import autoclip.submit.contentrewards as cr

    state = {"ids": []}

    def join_campaign(*a, **k):
        url = next(x for x in [*a, *k.values()] if isinstance(x, str) and x.startswith("http"))
        state["ids"].append(str(url).rsplit("/", 1)[-1])
        return SimpleNamespace(status="joined", footage_urls=[], detail="stub")

    monkeypatch.setattr(cr, "join_campaign", join_campaign)
    return state


def install_fetch(monkeypatch, env, tmp_path, per_campaign=3):
    import autoclip.fetch as fetchmod
    from autoclip.types import Source

    def run(*a, **k):
        cid = a[2] if len(a) > 2 else k["campaign_id"]
        out = []
        for sha in add_sources(env, cid, per_campaign):
            p = tmp_path / f"{sha}.mp4"
            p.write_bytes(b"\x00" * 64)
            out.append(Source(campaign_id=cid, path=str(p), sha256=sha))
        return out

    monkeypatch.setattr(fetchmod, "run", run)


def drain(env, loop, now, max_steps=60) -> int:
    """Run heavy jobs the way the worker does until the picker has nothing."""
    steps = 0
    for _ in range(max_steps):
        if loop.pick_heavy_job(env.conn, env.cfg, now) is None:
            break
        loop.heavy_job(env.cfg)
        steps += 1
    return steps


def run_ticks(env, loop, now, n):
    st = loop.State()
    try:
        for _ in range(n):
            loop.tick(env.conn, env.cfg, st, wait_heavy=True, now=now)
    finally:
        st.pool.shutdown(wait=False)
        st.research_pool.shutdown(wait=False)


def log_records(env) -> list[dict]:
    out = []
    if env.cfg.logs_dir.exists():
        for p in sorted(env.cfg.logs_dir.glob("*.jsonl")):
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    return out


def needs_you_lines(env) -> list[str]:
    p = env.cfg.logs_dir / "needs-you.md"
    return p.read_text(encoding="utf-8").splitlines() if p.exists() else []


def notices(env, phrase=NOTICE) -> int:
    """How many times the owner was told: the larger of the notify_owner log events and the needs-you lines."""
    logged = [r for r in log_records(env) if r.get("notify_owner") and phrase in str(r.get("msg", "")).lower()]
    lines = [ln for ln in needs_you_lines(env) if phrase in ln.lower()]
    return max(len(logged), len(lines))


def owner_text(env) -> str:
    logged = [str(r.get("msg", "")) for r in log_records(env) if r.get("notify_owner")]
    return "\n".join(logged + needs_you_lines(env))


def notice_reasons(env) -> list[str]:
    """One entry per notice: from needs-you.md when it has the notice, else from the notify_owner log records
    (the same event is written to both, so they are never added together)."""
    pat = r"no footage produced a usable clip \((.*?)\); skipped"
    from_file = [m for ln in needs_you_lines(env) for m in re.findall(pat, ln)]
    if from_file:
        return from_file
    return [m for r in log_records(env) if r.get("notify_owner") for m in re.findall(pat, str(r.get("msg", "")))]


# ----------------------------------------------------------------------------------------------------------
# 1. the exception classes and the classification of the publikclip error text
# ----------------------------------------------------------------------------------------------------------
def test_the_verdict_classes_form_the_spec_hierarchy():
    import autoclip.clip as clip

    assert issubclass(clip.SourceVerdict, RuntimeError)
    assert issubclass(clip.NoSpeech, clip.SourceVerdict)
    assert issubclass(clip.NoUsableClip, clip.SourceVerdict)
    assert not issubclass(clip.NoUsableClip, clip.NoSpeech)
    assert not issubclass(clip.NoSpeech, clip.NoUsableClip)


def run_pipeline(env, tmp_path, sha="unit-src"):
    import autoclip.clip as clip
    from autoclip.types import Source

    src = Source(campaign_id="cr-unit", path=f"/tmp/autoclip-{sha}.mp4", sha256=sha)
    return clip._run_pipeline(env.cfg, src, tmp_path / "options.json")


@pytest.mark.parametrize("how, reason", [
    (f"profile:{REASON}", REASON),
    (f"music:{OTHER_REASON}", OTHER_REASON),
    ("bare", None),
])
def test_the_publikclip_profile_rules_error_becomes_no_usable_clip(env, pk, tmp_path, how, reason):
    import autoclip.clip as clip

    pk(default=how)
    with pytest.raises(clip.NoUsableClip) as info:
        run_pipeline(env, tmp_path)
    assert isinstance(info.value, clip.SourceVerdict) and not isinstance(info.value, clip.NoSpeech)
    assert "profile rules" in str(info.value)
    if reason:
        assert reason in str(info.value)


def test_no_speech_is_still_no_speech_and_a_source_verdict(env, pk, tmp_path):
    import autoclip.clip as clip

    pk(default="nospeech")
    with pytest.raises(clip.NoSpeech) as info:
        run_pipeline(env, tmp_path)
    assert isinstance(info.value, clip.SourceVerdict) and not isinstance(info.value, clip.NoUsableClip)


@pytest.mark.parametrize("how", [
    "fault",
    "error:Traceback (most recent call last):\n  File \"render.py\", line 88, in render\nKeyError: 'segments'",
    "error:unknown profile 'autoclip' (profile rules file is missing)",
    "error:ffmpeg exited with code 1 while rendering clip 0",
])
def test_a_real_fault_stays_a_plain_runtime_error(env, pk, tmp_path, how):
    import autoclip.clip as clip

    pk(default=how)
    with pytest.raises(RuntimeError) as info:
        run_pipeline(env, tmp_path)
    verdicts = tuple(getattr(clip, n) for n in ("SourceVerdict", "NoSpeech", "NoUsableClip") if hasattr(clip, n))
    assert not isinstance(info.value, verdicts), "a crash is not a verdict about the footage"
    assert str(info.value).startswith("publikclip failed")


# ----------------------------------------------------------------------------------------------------------
# 2. what the loop does with a no-usable-clip source
# ----------------------------------------------------------------------------------------------------------
def test_three_rejected_sources_then_a_good_one_keeps_rendering_and_makes_clips(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 4)
    fake = pk({shas[0]: PROFILE, shas[1]: PROFILE, shas[2]: PROFILE, shas[3]: "ok"})
    drain(env, loop, now)
    assert sorted(fake.calls) == sorted(shas), f"every source is tried exactly once, got {fake.calls}"
    assert noclip(env) == {s: REASON for s in shas[:3]}
    assert fail_clip(env) == {}, "a verdict about the footage is not a clip failure"
    assert signatures(env) == [], "self-heal never saw these"
    assert render_muted(env, sh) is None
    made = env.rows("SELECT source_sha256 FROM clips WHERE campaign_id='cr-a'")
    assert len(made) == 2 and {r[0] for r in made} == {shas[3]}, "the fourth source produced its clips"
    assert kv(env, f"clipped:{shas[3]}") == "2"
    assert kv(env, f"nospeech:{shas[3]}") is None and kv(env, f"noclip:{shas[3]}") is None
    assert loop.pending_joined(env.conn) == [], "a productive campaign is not pending"
    assert notices(env) == 0, "a campaign that produced clips is not skipped, so the owner hears nothing"


def test_the_good_source_can_come_first_and_the_rejected_ones_still_do_not_mute(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 4)
    pk({shas[0]: "ok", shas[1]: PROFILE, shas[2]: PROFILE, shas[3]: PROFILE})
    drain(env, loop, now)
    assert set(noclip(env)) == set(shas[1:])
    assert fail_clip(env) == {} and signatures(env) == [] and render_muted(env, sh) is None
    assert len(env.rows("SELECT id FROM clips WHERE source_sha256=?", (shas[0],))) == 2


def test_the_reason_in_parentheses_is_what_gets_stored(env, loop, pk, now):
    add_joined(env, "cr-a")
    (sha,) = add_sources(env, "cr-a", 1)
    pk({sha: f"profile:{OTHER_REASON}"})
    loop.heavy_job(env.cfg)
    assert kv(env, f"noclip:{sha}") == OTHER_REASON


def test_a_rejection_without_a_parenthesised_reason_is_still_a_verdict(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 3)
    pk(default="bare")
    drain(env, loop, now)
    assert set(noclip(env)) == set(shas), "every source has a noclip verdict even with no reason text"
    assert all(v is not None for v in noclip(env).values())
    assert fail_clip(env) == {} and signatures(env) == [] and render_muted(env, sh) is None
    assert loop.pending_joined(env.conn) == []


def test_the_music_variant_is_the_same_verdict(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 3)
    pk(default="music:clip 2: music_overlap")
    drain(env, loop, now)
    assert noclip(env) == {s: "clip 2: music_overlap" for s in shas}
    assert fail_clip(env) == {} and signatures(env) == [] and render_muted(env, sh) is None
    assert loop.pending_joined(env.conn) == []


def test_a_rejected_source_is_not_counted_as_a_clip_failure_and_is_not_retried(env, loop, pk, now):
    add_joined(env, "cr-a")
    (sha,) = add_sources(env, "cr-a", 1)
    fake = pk({sha: PROFILE})
    loop.heavy_job(env.cfg)
    assert fail_clip(env) == {}
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None
    drain(env, loop, now)
    assert fake.calls == [sha], "the verdict is final: publikclip ran once"


def test_the_loop_moves_on_to_the_next_source_after_a_rejection(env, loop, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 3)
    pk(default=PROFILE)
    first = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert first[0] == "clip"
    loop.heavy_job(env.cfg)
    second = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert second is not None and second[0] == "clip" and job_sha(second) != job_sha(first)
    assert job_sha(second) in shas


def test_a_rejection_is_logged_as_a_warning(env, loop, pk):
    add_joined(env, "cr-a")
    (sha,) = add_sources(env, "cr-a", 1)
    pk({sha: PROFILE})
    loop.heavy_job(env.cfg)
    warns = [r for r in log_records(env) if r.get("level") == "warn"
             and (sha in json.dumps(r) or "originality_two_layer_share" in json.dumps(r))]
    assert warns, "a warn event names the source or the reason"


def test_a_clip_stage_that_raises_no_usable_clip_is_handled_the_same_way(env, loop, sh, monkeypatch, now):
    """The seam used by the join gate suite: clip.run itself is stubbed and raises the verdict."""
    import autoclip.clip as clip

    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 3)

    def run(conn, cfg, source, campaign):
        raise clip.NoUsableClip(f"publikclip failed: autoclip: no clip passed the profile rules ({REASON})")

    monkeypatch.setattr(clip, "run", run)
    drain(env, loop, now)
    assert noclip(env) == {s: REASON for s in shas}
    assert fail_clip(env) == {} and signatures(env) == [] and render_muted(env, sh) is None


# ----------------------------------------------------------------------------------------------------------
# 3. control: a genuine code fault still counts and still mutes
# ----------------------------------------------------------------------------------------------------------
FAULTS = [
    pytest.param("fault", id="exit-1-no-result"),
    pytest.param("error:Traceback (most recent call last):\n  File \"render.py\", line 88, in render\n"
                 "KeyError: 'segments'", id="traceback"),
    pytest.param("error:unknown profile 'autoclip' (profile rules file is missing)", id="mentions-profile-rules"),
]


@pytest.mark.parametrize("how", FAULTS)
def test_three_identical_real_faults_still_mute_the_render_lane(env, loop, sh, pk, now, how):
    add_joined(env, "cr-a")
    add_sources(env, "cr-a", 3)
    pk(default=how)
    drain(env, loop, now)
    rows = signatures(env)
    assert len(rows) == 1 and rows[0]["count"] == 3 and rows[0]["status"] == "muted"
    assert render_muted(env, sh) == rows[0]["sig"]
    assert noclip(env) == {}, "a crash is not a verdict about the footage"
    assert sum(int(v) for v in fail_clip(env).values()) == 3, "each failure is counted as before"
    assert loop.pick_heavy_job(env.conn, env.cfg, now) is None, "a muted lane picks no clip job"


def test_a_single_real_fault_is_a_clip_failure_as_before(env, loop, pk):
    add_joined(env, "cr-a")
    (sha,) = add_sources(env, "cr-a", 1)
    pk({sha: "fault"})
    loop.heavy_job(env.cfg)
    assert fail_clip(env) == {f"fail:clip:{sha}": "1"}
    assert noclip(env) == {} and kv(env, f"nospeech:{sha}") is None


def test_rejected_sources_do_not_add_to_the_self_heal_count_of_a_real_fault(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 3)
    fake = pk({shas[0]: PROFILE, shas[1]: PROFILE, shas[2]: "fault"})
    drain(env, loop, now)
    attempts = fake.calls.count(shas[2])
    rows = signatures(env)
    assert len(rows) == 1, f"only the real fault is a signature, got {rows}"
    assert rows[0]["count"] == attempts, "the count is the number of real faults, nothing else"
    for sha in set(fake.calls) - {shas[2]}:
        assert kv(env, f"noclip:{sha}") == REASON and f"fail:clip:{sha}" not in fail_clip(env)


# ----------------------------------------------------------------------------------------------------------
# 4. the join gate
# ----------------------------------------------------------------------------------------------------------
def test_a_campaign_whose_every_source_was_rejected_releases_the_join_gate(env, loop, sh, pk, now):
    add_joined(env, "cr-a", 90)
    add_campaign(env, "cr-b", 80)
    add_sources(env, "cr-a", 3)
    pk(default=PROFILE)
    for judged in (1, 2, 3):
        loop.heavy_job(env.cfg)
        assert len(noclip(env)) == judged
        if judged < 3:
            assert loop.pending_joined(env.conn) == ["cr-a"], "still has sources to try: still pending"
            job = loop.pick_heavy_job(env.conn, env.cfg, now)
            assert job is not None and job[0] == "clip", "no join while footage is left to clip"
    assert loop.pending_joined(env.conn) == []
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "join" and job_cid(job) == "cr-b"
    assert render_muted(env, sh) is None


def test_the_released_gate_still_respects_the_daily_join_budget(env, loop, pk, now):
    add_joined(env, "cr-a", 90)
    add_campaign(env, "cr-b", 80)
    add_sources(env, "cr-a", 3)
    pk(default=PROFILE)
    drain(env, loop, now)
    assert loop.pending_joined(env.conn) == []
    seed_joins(env, now, 10)
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is None or job[0] != "join", "the budget is spent, so no join even though nothing is pending"


@pytest.mark.parametrize("cap", [2, 3])
def test_every_campaign_with_unusable_footage_lets_the_next_one_join_up_to_the_cap(env, loop, sh, pk, monkeypatch,
                                                                                   tmp_path, now, cap):
    use_settings(env, top_n_campaigns=10, max_joins_per_day=cap)
    ids = ["cr-a", "cr-b", "cr-c", "cr-d"]
    for score, cid in zip((90, 80, 70, 60), ids):
        add_campaign(env, cid, score)
    joins = install_join(monkeypatch)
    install_fetch(monkeypatch, env, tmp_path, per_campaign=3)
    pk(default=PROFILE)
    drain(env, loop, now, max_steps=120)
    assert joins["ids"] == ids[:cap], "each dead campaign frees the gate for the next, in score order, until the cap"
    assert joins_total(env) == cap
    assert len(noclip(env)) == 3 * cap
    assert fail_clip(env) == {} and signatures(env) == [] and render_muted(env, sh) is None
    assert env.rows("SELECT status FROM campaigns WHERE id=?", (ids[cap],))[0][0] == "open"
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is None or job[0] != "join"


def test_a_campaign_with_one_unjudged_source_still_holds_the_gate(env, loop, pk, now):
    add_joined(env, "cr-a", 90)
    add_campaign(env, "cr-b", 80)
    shas = add_sources(env, "cr-a", 3)
    for s in shas[:2]:
        kv_set(env, f"noclip:{s}", REASON)
    assert loop.pending_joined(env.conn) == ["cr-a"]
    job = loop.pick_heavy_job(env.conn, env.cfg, now)
    assert job is not None and job[0] == "clip" and job_sha(job) == shas[2]


def test_a_campaign_whose_sources_are_all_verdicts_is_not_pending_whatever_the_mix(env, loop):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 3)
    kv_set(env, f"nospeech:{shas[0]}", "1")
    kv_set(env, f"noclip:{shas[1]}", REASON)
    kv_set(env, f"noclip:{shas[2]}", OTHER_REASON)
    assert loop.pending_joined(env.conn) == []


# ----------------------------------------------------------------------------------------------------------
# 5. the owner is told once
# ----------------------------------------------------------------------------------------------------------
def test_the_owner_is_told_once_with_the_exact_message(env, loop, pk, now):
    add_joined(env, "cr-a", title="Clip the Daily Podcast")
    add_sources(env, "cr-a", 3)
    pk(default=PROFILE)
    drain(env, loop, now)
    expected = f"campaign cr-a (Clip the Daily Podcast): {NOTICE} ({REASON}); skipped"
    assert expected in owner_text(env), owner_text(env)
    assert notices(env) == 1
    assert kv(env, "noclip_notified:cr-a") is not None


def test_exactly_one_notice_across_many_ticks_and_picks(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    add_sources(env, "cr-a", 3)
    pk(default=PROFILE)
    run_ticks(env, loop, now, 8)
    for _ in range(5):
        loop.pick_heavy_job(env.conn, env.cfg, now)
        loop.heavy_job(env.cfg)
    assert notices(env) == 1, owner_text(env)
    assert render_muted(env, sh) is None and fail_clip(env) == {}
    assert len(noclip(env)) == 3


def test_each_campaign_gets_its_own_single_notice(env, loop, pk, now):
    add_joined(env, "cr-a", 90, title="Clip the Daily Podcast")
    add_joined(env, "cr-b", 80, title="Clip the Weekly Interview")
    add_sources(env, "cr-a", 2)
    add_sources(env, "cr-b", 2)
    pk(default=PROFILE)
    drain(env, loop, now)
    run_ticks(env, loop, now, 3)
    text = owner_text(env)
    assert f"campaign cr-a (Clip the Daily Podcast): {NOTICE}" in text
    assert f"campaign cr-b (Clip the Weekly Interview): {NOTICE}" in text
    assert notices(env) == 2
    assert kv(env, "noclip_notified:cr-a") is not None and kv(env, "noclip_notified:cr-b") is not None


def test_no_notice_while_some_source_is_still_to_be_judged(env, loop, pk):
    add_joined(env, "cr-a")
    add_sources(env, "cr-a", 3)
    pk(default=PROFILE)
    loop.heavy_job(env.cfg)
    loop.heavy_job(env.cfg)
    assert notices(env) == 0 and kv(env, "noclip_notified:cr-a") is None


def test_a_campaign_that_got_clips_is_not_announced_as_skipped(env, loop, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 3)
    pk({shas[0]: PROFILE, shas[1]: PROFILE, shas[2]: "ok"})
    drain(env, loop, now)
    run_ticks(env, loop, now, 2)
    assert notices(env) == 0 and kv(env, "noclip_notified:cr-a") is None


def test_the_notice_reason_is_one_of_the_source_reasons(env, loop, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 3)
    pk({shas[0]: PROFILE, shas[1]: f"profile:{OTHER_REASON}", shas[2]: PROFILE})
    drain(env, loop, now)
    reasons = notice_reasons(env)
    assert len(reasons) == 1 and reasons[0] in {REASON, OTHER_REASON}, owner_text(env)


# ----------------------------------------------------------------------------------------------------------
# 6. nospeech and noclip together, and nospeech alone is unchanged
# ----------------------------------------------------------------------------------------------------------
def test_a_mix_of_no_speech_and_rejected_sources_is_one_dead_campaign(env, loop, sh, pk, monkeypatch, now):
    joins = install_join(monkeypatch)
    add_joined(env, "cr-a", 90)
    add_campaign(env, "cr-b", 80)
    shas = add_sources(env, "cr-a", 3)
    pk({shas[0]: "nospeech", shas[1]: PROFILE, shas[2]: f"profile:{OTHER_REASON}"})
    drain(env, loop, now)
    assert nospeech_keys(env) == {shas[0]}
    assert set(noclip(env)) == set(shas[1:]), "each source carries exactly one verdict"
    assert fail_clip(env) == {} and signatures(env) == [] and render_muted(env, sh) is None
    assert loop.pending_joined(env.conn) == []
    assert joins["ids"] == ["cr-b"], "the dead campaign freed the gate, so cr-b was joined during the drain"
    assert env.rows("SELECT status FROM campaigns WHERE id=?", ("cr-b",))[0][0] == "joined"
    assert notices(env) == 1, "the owner hears about this campaign once"
    assert kv(env, "noclip_notified:cr-a") is not None


def test_a_mix_with_one_good_source_is_productive_and_silent(env, loop, sh, pk, now):
    add_joined(env, "cr-a")
    shas = add_sources(env, "cr-a", 4)
    pk({shas[0]: "nospeech", shas[1]: PROFILE, shas[2]: PROFILE, shas[3]: "ok"})
    drain(env, loop, now)
    assert render_muted(env, sh) is None and fail_clip(env) == {}
    assert len(env.rows("SELECT id FROM clips WHERE source_sha256=?", (shas[3],))) == 2
    assert loop.pending_joined(env.conn) == []
    assert notices(env) == 0


def test_a_campaign_of_only_speechless_footage_still_gets_the_nospeech_notice_once(env, loop, sh, pk, now):
    add_joined(env, "cr-a", 90)
    add_campaign(env, "cr-b", 80)
    shas = add_sources(env, "cr-a", 3)
    pk(default="nospeech")
    drain(env, loop, now)
    run_ticks(env, loop, now, 3)
    assert nospeech_keys(env) == set(shas) and noclip(env) == {}
    assert notices(env, "no speech") == 1
    assert fail_clip(env) == {} and render_muted(env, sh) is None
    assert loop.pending_joined(env.conn) == []


# ----------------------------------------------------------------------------------------------------------
# 7. the janitor
# ----------------------------------------------------------------------------------------------------------
@pytest.fixture
def janitor():
    return importlib.import_module("autoclip.janitor")


def resolved(paths) -> set[Path]:
    return {Path(p).resolve() for p in paths}


def sweep(janitor, env, now=NOW, **kw):
    return janitor.sweep(env.conn, env.cfg, now=now, **kw)


def mark_noclip_spent(env, sha: str, reason: str = REASON) -> None:
    kv_set(env, f"noclip:{sha}", reason)
    kv_set(env, f"noclip_meta:{sha}", json.dumps({
        "engine_head": "", "ts": NOW.isoformat(), "counts": {}, "retries": 1,
    }))


def test_the_janitor_deletes_a_source_flagged_no_usable_clip(janitor, env):
    add_campaign(env, "cr-open", 50)
    sha, src = add_source_file(env, "cr-open", "episode")
    mark_noclip_spent(env, sha)
    res = sweep(janitor, env)
    assert not src.exists()
    assert src.resolve() in resolved(res["deleted"])
    assert res["errors"] == []
    assert [r[0] for r in env.rows("SELECT sha256 FROM sources")] == [sha], "the row stays so it is never fetched again"


def test_the_janitor_keeps_a_sibling_source_that_has_no_verdict(janitor, env):
    add_campaign(env, "cr-open", 50)
    bad, bad_file = add_source_file(env, "cr-open", "rejected")
    good, good_file = add_source_file(env, "cr-open", "still-to-clip")
    mark_noclip_spent(env, bad)
    sweep(janitor, env)
    assert not bad_file.exists()
    assert good_file.exists(), "a source with no verdict and no clips in an open campaign is footage still to be used"


def test_the_janitor_dry_run_leaves_a_noclip_source_alone(janitor, env):
    add_campaign(env, "cr-open", 50)
    sha, src = add_source_file(env, "cr-open", "episode")
    mark_noclip_spent(env, sha)
    sweep(janitor, env, dry_run=True)
    assert src.exists()


def test_a_second_sweep_after_a_noclip_deletion_is_clean(janitor, env):
    add_campaign(env, "cr-open", 50)
    sha, src = add_source_file(env, "cr-open", "episode")
    mark_noclip_spent(env, sha)
    sweep(janitor, env)
    again = sweep(janitor, env)
    assert again["errors"] == [] and again["deleted"] == [] and again["freed_bytes"] == 0


def test_footage_rejected_by_the_real_loop_is_removed_by_the_next_sweep(janitor, env, loop, pk):
    add_joined(env, "cr-a")
    rejected = [add_source_file(env, "cr-a", f"ep{i}") for i in range(3)]
    kept_sha, kept_file = add_source_file(env, "cr-a", "ep-good")
    fake = pk({**{sha: PROFILE for sha, _ in rejected}, kept_sha: "ok"})
    for _ in range(4):
        loop.heavy_job(env.cfg)
    assert sorted(fake.calls) == sorted([s for s, _ in rejected] + [kept_sha])
    assert set(noclip(env)) == {s for s, _ in rejected}
    # R5: freshly rejected noclip footage (retries 0, < 14 days old) is kept for a retry; clipped footage is freed.
    sweep(janitor, env, now=NOW)
    for _sha, path in rejected:
        assert path.exists(), f"{path} must be kept while retry is still available and verdict < 14 days old"
    assert not kept_file.exists(), "a source that was clipped is deleted by the existing rule"
    # Once 14 days old, the rejected footage is spent and freed by the janitor.
    sweep(janitor, env, now=NOW + timedelta(days=14))
    for _sha, path in rejected:
        assert not path.exists(), f"{path} is 14 days old and spent, so it must be freed"
