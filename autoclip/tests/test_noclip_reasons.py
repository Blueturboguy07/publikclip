"""Real reject reasons, parsed counts, stored verdict metadata, and report rejects (ROUND-SPEC.md R1, R2, R3, R6).

Written strictly from ROUND-SPEC.md and existing test helpers (never reading autoclip/src).

Covers:
  R1. clip.NoUsableClip(msg).reason: text inside the last pair of parentheses whether or not a period and
      whitespace follow; default "no clip passed the profile rules" only when there are no parentheses or
      they are empty.
  R2. clip.NoUsableClip(msg).counts: dict mapping reject code -> candidate count, parsing ";"-separated
      "clip <n>: <codes>" items with comma, plus or space separators; {} for "(no finalists)" or no parens.
  R3. Loop verdict storage: kv noclip:<sha> = R1 reason text; kv noclip_meta:<sha> = JSON
      {"engine_head", "ts", "counts", "retries"} with retries 0 on first verdict and engine HEAD from the
      real engine git repo ("" if unknown).
  R6. Remote status report: campaign entry key "rejects" summing meta counts over current noclip sources
      formatted as "code count, code count" (highest count first, ties by code name, "" when none), and
      format_status appending ", rejects: <text>" to the campaign line when non-empty.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import subprocess
import zlib
from datetime import datetime, timezone
from pathlib import Path

import pytest

from conftest import make_campaign
from loopkit import loop_accounts, neutralize_stages, utcnow
from test_remote_visibility import NOW as REMOTE_NOW, errors_of, fmt, lines_of, overlay, world  # noqa: F401
from test_source_verdicts import (
    NOTICE,
    add_joined,
    add_source_file,
    drain,
    fail_clip,
    kv,
    kv_set,
    noclip,
    nospeech_keys,
    owner_text,
    use_settings,
)

# Captured at import time before conftest.guards patches subprocess during tests.
_REAL_POPEN = subprocess.Popen
_REAL_RUN = subprocess.run
_REAL_CALL = subprocess.call
_REAL_CHECK_CALL = subprocess.check_call
_REAL_CHECK_OUTPUT = subprocess.check_output

EM_DASH = chr(0x2014)
DEFAULT_REASON = "no clip passed the profile rules"
SPEC_REASON = (
    "clip 0: originality_two_layer_share; "
    "clip 1: dead_air_first_2s; "
    "clip 2: starts_mid_sentence, dead_air_first_2s"
)
SPEC_MSG = f"autoclip: no clip passed the profile rules ({SPEC_REASON})."
SPEC_COUNTS = {
    "originality_two_layer_share": 1,
    "dead_air_first_2s": 2,
    "starts_mid_sentence": 1,
}
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


# ----------------------------------------------------------------------------------------------------------
# Real git engine repo and guarded subprocess dispatcher
# ----------------------------------------------------------------------------------------------------------
def _git_env(ceiling: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="noclip-test",
        GIT_AUTHOR_EMAIL="noclip-test@example.invalid",
        GIT_COMMITTER_NAME="noclip-test",
        GIT_COMMITTER_EMAIL="noclip-test@example.invalid",
        GIT_CEILING_DIRECTORIES=str(ceiling.resolve()),
    )
    return env


def _run_git(cwd: Path, ceiling: Path, *args: str) -> str:
    p = _REAL_POPEN(
        ["git", *args],
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_git_env(ceiling),
    )
    out, err = p.communicate(timeout=60)
    assert p.returncode == 0, f"git {' '.join(args)} failed in {cwd}: {err}"
    return out


class EngineRepo:
    """A real local git repository standing in for the publikclip engine repo."""

    def __init__(self, path: Path, ceiling: Path) -> None:
        self.path = path
        self.ceiling = ceiling
        self._rev = 1
        prof = path / "pipeline" / "publikclip_pipeline" / "autoclip_profile"
        prof.mkdir(parents=True, exist_ok=True)
        (prof / "rules.txt").write_text("v1\n", encoding="utf-8")
        _run_git(path, ceiling, "init", "-q", "-b", "main")
        _run_git(path, ceiling, "add", ".")
        _run_git(path, ceiling, "commit", "-q", "-m", "engine v1")

    def head(self) -> str:
        return _run_git(self.path, self.ceiling, "rev-parse", "HEAD").strip()

    def advance(self, label: str | None = None) -> str:
        self._rev += 1
        tag = label or f"v{self._rev}"
        f = self.path / "pipeline" / "publikclip_pipeline" / "autoclip_profile" / "rules.txt"
        f.write_text(f"{tag}\n", encoding="utf-8")
        _run_git(self.path, self.ceiling, "add", ".")
        _run_git(self.path, self.ceiling, "commit", "-q", "-m", f"engine {tag}")
        return self.head()


class FakeProc:
    def __init__(self, lines: list[str], code: int) -> None:
        self.stdout = iter(line + "\n" for line in lines)
        self._code = code

    def wait(self, timeout=None) -> int:
        return self._code

    def kill(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakePublikclip:
    """Emits the real publikclip --jsonl event stream, including messages with trailing periods."""

    def __init__(self, tmp_path: Path, behaviours: dict[str, str] | None, default: str) -> None:
        self.jobs = tmp_path / "pk-jobs"
        self.behaviours = dict(behaviours or {})
        self.default = default
        self.calls: list[str] = []

    def how(self, sha: str) -> str:
        return self.behaviours.get(sha, self.default)

    def __call__(self, cmd, *a, **k) -> FakeProc:
        argv = [str(x) for x in cmd]
        src = argv[argv.index("--jsonl") + 2]
        sha = Path(src).stem.removeprefix("autoclip-")
        self.calls.append(sha)
        return FakeProc(*self._script(sha, self.how(sha)))

    def _script(self, sha: str, how: str) -> tuple[list[str], int]:
        job = self.jobs / sha
        job.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps({"event": "job", "dir": str(job)}),
            json.dumps({"event": "progress", "stage": "transcribe", "message": "done"}),
        ]
        if how == "ok":
            base = zlib.crc32(sha.encode()) % 5000
            outputs = []
            for i in range(2):
                mp4 = job / f"clip{i}.mp4"
                mp4.write_bytes(b"not really a video")
                outputs.append({
                    "clip": i, "path": str(mp4), "duration": 32.0, "score": 80.0 - i,
                    "best_platform": "instagram", "originality": ["context_card"],
                    "caption_preset": "bold", "card_style": "a", "phash": f"ph-{sha}-{i}",
                    "segments": [{"start": base + 40.0 * i, "end": base + 40.0 * i + 32.0}],
                })
            (job / "render.json").write_text(json.dumps({"outputs": outputs}))
            (job / "score.json").write_text(json.dumps(
                {"clips": [{"summary": "He quit a six figure job for this one idea"}] * 2}
            ))
            lines.append(json.dumps({"event": "result", "ok": True}))
            return lines, 0
        if how == "fault":
            return lines, 1
        if how == "nospeech":
            err = "No speech was found in the audio track of the source"
        elif how == "bare":
            err = "autoclip: no clip passed the profile rules"
        elif how.startswith("raw:"):
            err = how.split(":", 1)[1]
        elif how.startswith("profile_dot:"):
            err = f"autoclip: no clip passed the profile rules ({how.split(':', 1)[1]})."
        elif how.startswith("music_dot:"):
            err = f"autoclip: no music clip passed the profile rules ({how.split(':', 1)[1]})."
        else:
            raise AssertionError(f"unknown fake behaviour {how!r}")
        lines.append(json.dumps({"event": "result", "ok": False, "error": err}))
        return lines, 1


def install_subprocess_router(monkeypatch, tmp_path: Path, fake_pk: FakePublikclip | None = None) -> None:
    """Allow real git inside tmp_path, route publikclip to fake_pk, block everything else."""
    root = tmp_path.resolve()

    def inside(p) -> bool:
        try:
            q = Path(p).resolve()
        except OSError:
            return False
        return q == root or root in q.parents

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
            child_env.setdefault("GIT_CEILING_DIRECTORIES", str(root))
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


# ----------------------------------------------------------------------------------------------------------
# Fixtures and helpers
# ----------------------------------------------------------------------------------------------------------
@pytest.fixture
def loop():
    return importlib.import_module("autoclip.loop")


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
    def install(behaviours: dict[str, str] | None = None, default: str = "ok") -> FakePublikclip:
        fake = FakePublikclip(tmp_path, behaviours, default)
        install_subprocess_router(monkeypatch, tmp_path, fake_pk=fake)
        return fake

    return install


def meta_of(env, sha: str) -> dict | None:
    raw = kv(env, f"noclip_meta:{sha}")
    if raw is None:
        return None
    return json.loads(raw) if isinstance(raw, str) else raw


def sha_of(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def seed_source_row(env, cid: str, name: str) -> str:
    sha = sha_of(f"{cid}/{name}")
    p = env.cfg.sources_dir / cid / f"{sha}.mp4"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x01" * 1024)
    env.conn.execute(
        "INSERT INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
        (sha, cid, str(p), NOW.isoformat()),
    )
    env.conn.commit()
    return sha


def entry_of(st: dict, cid: str) -> dict:
    matches = [e for e in st["campaigns"] if e["id"] == cid]
    assert len(matches) == 1, f"expected one entry for {cid}, got {matches}"
    return matches[0]


# ==========================================================================================================
# R1. Reason text
# ==========================================================================================================
def test_r1_reason_from_real_engine_message_with_trailing_period():
    from autoclip import clip

    exc = clip.NoUsableClip(SPEC_MSG)
    assert exc.reason == SPEC_REASON

    wrapped = clip.NoUsableClip(f"publikclip failed: {SPEC_MSG}")
    assert wrapped.reason == SPEC_REASON


@pytest.mark.parametrize("suffix", ["", ".", ". ", ".\n", ".  \t\n", "  ", "\n"])
def test_r1_reason_with_or_without_trailing_period_and_whitespace(suffix):
    from autoclip import clip

    inner = "clip 0: originality_two_layer_share; clip 1: dead_air_first_2s"
    msg = f"publikclip failed: autoclip: no clip passed the profile rules ({inner}){suffix}"
    assert clip.NoUsableClip(msg).reason == inner


def test_r1_reason_from_music_variant_with_trailing_period():
    from autoclip import clip

    inner = "clip 0: music_overlap, beat_drift; clip 1: music_overlap"
    msg = f"publikclip failed: autoclip: no music clip passed the profile rules ({inner})."
    assert clip.NoUsableClip(msg).reason == inner


@pytest.mark.parametrize("msg", [
    "autoclip: no clip passed the profile rules (no finalists).",
    "autoclip: no clip passed the profile rules (no finalists)",
    "publikclip failed: autoclip: no clip passed the profile rules (no finalists). \n",
])
def test_r1_reason_from_no_finalists_with_and_without_period(msg):
    from autoclip import clip

    assert clip.NoUsableClip(msg).reason == "no finalists"


@pytest.mark.parametrize("suffix", [".", ""])
def test_r1_reason_uses_the_last_pair_of_parentheses(suffix):
    from autoclip import clip

    msg = (
        "publikclip failed (exit 1): autoclip: no clip passed the profile rules "
        f"(clip 0: dead_air_first_2s; clip 1: starts_mid_sentence){suffix}"
    )
    assert clip.NoUsableClip(msg).reason == "clip 0: dead_air_first_2s; clip 1: starts_mid_sentence"


@pytest.mark.parametrize("msg", [
    "autoclip: no clip passed the profile rules",
    "autoclip: no clip passed the profile rules.",
    "publikclip failed: autoclip: no music clip passed the profile rules",
    "autoclip: no clip passed the profile rules ()",
    "autoclip: no clip passed the profile rules ().",
    "autoclip: no clip passed the profile rules (   ).  ",
    "",
])
def test_r1_reason_falls_back_to_default_when_no_parens_or_empty_parens(msg):
    from autoclip import clip

    assert clip.NoUsableClip(msg).reason == DEFAULT_REASON


def test_r1_pipeline_raises_no_usable_clip_preserving_reason_with_trailing_period(engine_env, pk, tmp_path):
    from autoclip import clip
    from autoclip.types import Source

    env, _repo = engine_env
    pk(default=f"raw:{SPEC_MSG}")
    src = Source(campaign_id="cr-unit", path="/tmp/autoclip-unit-src.mp4", sha256="unit-src")
    with pytest.raises(clip.NoUsableClip) as info:
        clip._run_pipeline(env.cfg, src, tmp_path / "options.json")
    assert info.value.reason == SPEC_REASON


# ==========================================================================================================
# R2. Reason counts
# ==========================================================================================================
@pytest.mark.parametrize("prefix", ["", "publikclip failed: "])
def test_r2_counts_from_spec_example(prefix):
    from autoclip import clip

    exc = clip.NoUsableClip(prefix + SPEC_MSG)
    assert exc.counts == SPEC_COUNTS


def test_r2_counts_separators_commas_plus_and_spaces():
    from autoclip import clip

    msg = (
        "autoclip: no clip passed the profile rules ("
        "clip 0: dead_air_first_2s, starts_mid_sentence; "
        "clip 1: dead_air_first_2s+caption_density; "
        "clip 2: caption_density + too_short; "
        "clip 10: starts_mid_sentence audio_3db_drop"
        ")."
    )
    assert clip.NoUsableClip(msg).counts == {
        "dead_air_first_2s": 2,
        "starts_mid_sentence": 2,
        "caption_density": 2,
        "too_short": 1,
        "audio_3db_drop": 1,
    }


def test_r2_counts_single_candidate_and_music_variant():
    from autoclip import clip

    one = "autoclip: no clip passed the profile rules (clip 0: originality_two_layer_share)."
    assert clip.NoUsableClip(one).counts == {"originality_two_layer_share": 1}

    music = (
        "publikclip failed: autoclip: no music clip passed the profile rules "
        "(clip 0: music_overlap, beat_drift; clip 1: music_overlap)."
    )
    assert clip.NoUsableClip(music).counts == {"music_overlap": 2, "beat_drift": 1}


@pytest.mark.parametrize("msg", [
    "autoclip: no clip passed the profile rules (no finalists).",
    "autoclip: no clip passed the profile rules (no finalists)",
    "autoclip: no clip passed the profile rules",
    "autoclip: no clip passed the profile rules ().",
    "autoclip: no clip passed the profile rules (plain note without clip list).",
])
def test_r2_counts_empty_for_no_finalists_and_messages_without_candidate_items(msg):
    from autoclip import clip

    assert clip.NoUsableClip(msg).counts == {}


def test_r2_counts_uses_last_parentheses_pair():
    from autoclip import clip

    msg = (
        "publikclip failed (clip 99: wrong_outer_code): autoclip: no clip passed the profile rules "
        "(clip 0: dead_air_first_2s; clip 1: dead_air_first_2s, low_energy)."
    )
    assert clip.NoUsableClip(msg).counts == {"dead_air_first_2s": 2, "low_energy": 1}


def test_r2_pipeline_exception_carries_parsed_counts(engine_env, pk, tmp_path):
    from autoclip import clip
    from autoclip.types import Source

    env, _repo = engine_env
    pk(default=f"raw:{SPEC_MSG}")
    src = Source(campaign_id="cr-unit", path="/tmp/autoclip-unit-src.mp4", sha256="unit-src")
    with pytest.raises(clip.NoUsableClip) as info:
        clip._run_pipeline(env.cfg, src, tmp_path / "options.json")
    assert info.value.counts == SPEC_COUNTS


# ==========================================================================================================
# R3. What the loop stores at the verdict
# ==========================================================================================================
def test_r3_first_verdict_stores_real_reason_and_meta_with_engine_head_and_counts(engine_env, loop, pk, now):
    env, repo = engine_env
    head = repo.head()
    assert len(head) == 40
    add_joined(env, "cr-a")
    sha, _path = add_source_file(env, "cr-a", "ep0")
    pk({sha: f"raw:{SPEC_MSG}"})

    loop.heavy_job(env.cfg)

    assert kv(env, f"noclip:{sha}") == SPEC_REASON
    meta = meta_of(env, sha)
    assert meta is not None, "noclip_meta:<sha> must be stored on a NoUsableClip verdict"
    assert meta["engine_head"] == head
    assert meta["counts"] == SPEC_COUNTS
    assert meta["retries"] == 0
    ts = datetime.fromisoformat(meta["ts"])
    assert ts.tzinfo is not None, f"ts must be an ISO timestamp with timezone: {meta['ts']!r}"


def test_r3_no_finalists_and_bare_verdicts_store_empty_counts_and_meta(engine_env, loop, pk, now):
    env, repo = engine_env
    head = repo.head()
    add_joined(env, "cr-a")
    sha_nf, _ = add_source_file(env, "cr-a", "ep-nf")
    sha_bare, _ = add_source_file(env, "cr-a", "ep-bare")
    pk({sha_nf: "profile_dot:no finalists", sha_bare: "bare"})

    drain(env, loop, now)

    assert kv(env, f"noclip:{sha_nf}") == "no finalists"
    meta_nf = meta_of(env, sha_nf)
    assert meta_nf is not None
    assert meta_nf["engine_head"] == head
    assert meta_nf["counts"] == {}
    assert meta_nf["retries"] == 0

    assert kv(env, f"noclip:{sha_bare}") == DEFAULT_REASON
    meta_bare = meta_of(env, sha_bare)
    assert meta_bare is not None
    assert meta_bare["engine_head"] == head
    assert meta_bare["counts"] == {}
    assert meta_bare["retries"] == 0


def test_r3_music_variant_with_trailing_period_stores_reason_and_counts(engine_env, loop, pk, now):
    env, repo = engine_env
    head = repo.head()
    add_joined(env, "cr-a")
    sha, _ = add_source_file(env, "cr-a", "track0")
    pk({sha: "music_dot:clip 0: music_overlap, beat_drift; clip 1: music_overlap"})

    loop.heavy_job(env.cfg)

    assert kv(env, f"noclip:{sha}") == "clip 0: music_overlap, beat_drift; clip 1: music_overlap"
    meta = meta_of(env, sha)
    assert meta is not None
    assert meta["engine_head"] == head
    assert meta["counts"] == {"music_overlap": 2, "beat_drift": 1}
    assert meta["retries"] == 0


def test_r3_unknown_engine_head_stores_empty_string_in_meta(engine_env, loop, pk, monkeypatch, tmp_path, now):
    from autoclip import config

    env, _repo = engine_env
    nogit = tmp_path / "publikclip-nogit"
    (nogit / "pipeline" / "publikclip_pipeline" / "autoclip_profile").mkdir(parents=True)
    monkeypatch.setenv("PUBLIKCLIP_REPO", str(nogit))
    monkeypatch.setenv("PUBLIKCLIP_WORKTREE", str(nogit))
    env.cfg = config.load()

    add_joined(env, "cr-a")
    sha, _ = add_source_file(env, "cr-a", "ep0")
    pk({sha: f"raw:{SPEC_MSG}"})

    loop.heavy_job(env.cfg)

    assert kv(env, f"noclip:{sha}") == SPEC_REASON
    meta = meta_of(env, sha)
    assert meta is not None
    assert meta["engine_head"] == ""
    assert meta["counts"] == SPEC_COUNTS
    assert meta["retries"] == 0
    assert datetime.fromisoformat(meta["ts"])


def test_r3_owner_notice_carries_real_reason_not_default(engine_env, loop, pk, now):
    env, _repo = engine_env
    add_joined(env, "cr-a", title="Clip the Daily Podcast")
    sha, _ = add_source_file(env, "cr-a", "ep0")
    pk({sha: f"raw:{SPEC_MSG}"})

    drain(env, loop, now)

    text = owner_text(env)
    assert f"campaign cr-a (Clip the Daily Podcast): {NOTICE} ({SPEC_REASON}); skipped" in text, text


def test_r3_control_nospeech_fault_and_ok_do_not_write_noclip_meta(engine_env, loop, pk, now):
    """Control: non-NoUsableClip outcomes never write noclip or noclip_meta."""
    env, _repo = engine_env
    add_joined(env, "cr-a")
    sha_ns, _ = add_source_file(env, "cr-a", "ep-ns")
    sha_ok, _ = add_source_file(env, "cr-a", "ep-ok")
    sha_err, _ = add_source_file(env, "cr-a", "ep-err")
    pk({sha_ns: "nospeech", sha_ok: "ok", sha_err: "fault"})

    # Run three heavy jobs directly (fault may be retried, so pick specific count)
    drain(env, loop, now, max_steps=10)

    assert sha_ns in nospeech_keys(env)
    assert kv(env, f"noclip:{sha_ns}") is None and meta_of(env, sha_ns) is None
    assert kv(env, f"noclip:{sha_ok}") is None and meta_of(env, sha_ok) is None
    assert kv(env, f"noclip:{sha_err}") is None and meta_of(env, sha_err) is None
    assert f"fail:clip:{sha_err}" in fail_clip(env)


# ==========================================================================================================
# R6. Remote status report
# ==========================================================================================================
def test_r6_campaign_entry_has_rejects_empty_when_no_noclip_sources(world):
    world.podcast("cr-plain", "Podcast Plain")
    e = entry_of(world.tick(), "cr-plain")
    assert "rejects" in e
    assert e["rejects"] == "" and isinstance(e["rejects"], str)
    assert errors_of(world.tick()) == []


def test_r6_rejects_sums_counts_across_noclip_sources_ordered_by_count_then_code(world):
    world.podcast("cr-a", "Podcast Alpha", status="joined")
    s0 = seed_source_row(world.env, "cr-a", "ep0")
    s1 = seed_source_row(world.env, "cr-a", "ep1")
    s2 = seed_source_row(world.env, "cr-a", "ep2")

    kv_set(world.env, f"noclip:{s0}", SPEC_REASON)
    kv_set(world.env, f"noclip_meta:{s0}", json.dumps({
        "engine_head": "a" * 40, "ts": REMOTE_NOW.isoformat(),
        "counts": {"originality_two_layer_share": 1, "dead_air_first_2s": 2, "starts_mid_sentence": 1},
        "retries": 0,
    }))
    kv_set(world.env, f"noclip:{s1}", "clip 0: dead_air_first_2s; clip 1: caption_density")
    kv_set(world.env, f"noclip_meta:{s1}", json.dumps({
        "engine_head": "a" * 40, "ts": REMOTE_NOW.isoformat(),
        "counts": {"dead_air_first_2s": 1, "caption_density": 3},
        "retries": 0,
    }))
    kv_set(world.env, f"noclip:{s2}", "clip 0: originality_two_layer_share")
    kv_set(world.env, f"noclip_meta:{s2}", json.dumps({
        "engine_head": "a" * 40, "ts": REMOTE_NOW.isoformat(),
        "counts": {"originality_two_layer_share": 1},
        "retries": 1,
    }))

    # Totals: caption_density 3, dead_air_first_2s 3 (tie -> alphabetical), originality_two_layer_share 2, starts_mid_sentence 1
    e = entry_of(world.tick(), "cr-a")
    assert e.get("rejects") == "caption_density 3, dead_air_first_2s 3, originality_two_layer_share 2, starts_mid_sentence 1"


def test_r6_rejects_ignores_cleared_noclip_other_campaigns_nospeech_and_empty_counts(world):
    world.podcast("cr-a", "Podcast Alpha", status="joined")
    world.podcast("cr-b", "Podcast Beta", status="joined")

    # Active noclip on cr-a with counts
    active = seed_source_row(world.env, "cr-a", "active")
    kv_set(world.env, f"noclip:{active}", "clip 0: dead_air_first_2s")
    kv_set(world.env, f"noclip_meta:{active}", json.dumps({
        "engine_head": "a" * 40, "ts": REMOTE_NOW.isoformat(),
        "counts": {"dead_air_first_2s": 2}, "retries": 0,
    }))

    # Stale noclip_meta on cr-a whose noclip:<sha> was cleared (e.g. retried) -> must NOT count
    cleared = seed_source_row(world.env, "cr-a", "cleared")
    kv_set(world.env, f"noclip_meta:{cleared}", json.dumps({
        "engine_head": "a" * 40, "ts": REMOTE_NOW.isoformat(),
        "counts": {"stale_code": 9}, "retries": 0,
    }))

    # Legacy noclip on cr-a with no meta -> contributes nothing
    legacy = seed_source_row(world.env, "cr-a", "legacy")
    kv_set(world.env, f"noclip:{legacy}", DEFAULT_REASON)

    # noclip on cr-a with empty counts (no finalists) -> contributes nothing
    empty = seed_source_row(world.env, "cr-a", "empty")
    kv_set(world.env, f"noclip:{empty}", "no finalists")
    kv_set(world.env, f"noclip_meta:{empty}", json.dumps({
        "engine_head": "a" * 40, "ts": REMOTE_NOW.isoformat(),
        "counts": {}, "retries": 0,
    }))

    # nospeech on cr-a -> contributes nothing
    ns = seed_source_row(world.env, "cr-a", "nospeech")
    kv_set(world.env, f"nospeech:{ns}", "1")

    # noclip on cr-b -> belongs only to cr-b, never leaks into cr-a
    other = seed_source_row(world.env, "cr-b", "other")
    kv_set(world.env, f"noclip:{other}", "clip 0: music_overlap")
    kv_set(world.env, f"noclip_meta:{other}", json.dumps({
        "engine_head": "a" * 40, "ts": REMOTE_NOW.isoformat(),
        "counts": {"music_overlap": 4}, "retries": 0,
    }))

    st = world.tick()
    assert entry_of(st, "cr-a").get("rejects") == "dead_air_first_2s 2"
    assert entry_of(st, "cr-b").get("rejects") == "music_overlap 4"


@pytest.fixture
def real_clip_run():
    """Captured before the world fixture runs, because world neutralizes the clip stage."""
    import autoclip.clip as clipmod

    return clipmod.run


def test_r6_rejects_end_to_end_from_real_clip_verdicts(real_clip_run, world, loop, pk, monkeypatch, tmp_path):
    import autoclip.clip as clipmod

    neutralize_stages(monkeypatch)
    monkeypatch.setattr(clipmod, "run", real_clip_run)
    use_settings(world.env, top_n_campaigns=10, update_check_min=0)
    repo = EngineRepo(Path(world.env.cfg.publikclip_repo), ceiling=tmp_path)
    monkeypatch.setenv("PUBLIKCLIP_WORKTREE", str(repo.path))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve()))

    world.podcast("cr-a", "Podcast Alpha", status="joined")
    world.podcast("cr-plain", "Podcast Plain", status="joined")
    world.env.conn.execute("UPDATE campaigns SET score=50.0 WHERE id IN ('cr-a', 'cr-plain')")
    world.env.conn.commit()
    s0, _ = add_source_file(world.env, "cr-a", "ep0")
    s1, _ = add_source_file(world.env, "cr-a", "ep1")
    pk({
        s0: f"raw:{SPEC_MSG}",
        s1: "profile_dot:clip 0: starts_mid_sentence, dead_air_first_2s",
    })

    drain(world.env, loop, REMOTE_NOW)

    st = world.tick()
    want = "dead_air_first_2s 3, starts_mid_sentence 2, originality_two_layer_share 1"
    assert entry_of(st, "cr-a").get("rejects") == want
    assert entry_of(st, "cr-plain").get("rejects") == ""

    text = fmt(st)
    assert EM_DASH not in text
    out = lines_of(text)
    alpha_line = next(ln for ln in out if "Podcast Alpha" in ln)
    plain_line = next(ln for ln in out if "Podcast Plain" in ln)
    assert alpha_line.endswith(f", rejects: {want}"), alpha_line
    assert "rejects" not in plain_line, plain_line


def test_r6_format_status_appends_rejects_when_non_empty(world):
    base = {
        "id": "c1", "title": "Podcast Alpha", "niche": "", "status": "picked", "platforms": ["instagram"],
        "requires_sound": False, "ready": 3, "posted": 2, "posts": 5, "requirements": "", "blocked": "",
        "warnings": "",
    }
    st = overlay(world, post_plan=[], recent_posts=[], campaigns=[
        dict(base, rejects="dead_air_first_2s 2, originality_two_layer_share 1"),
        dict(base, id="c2", title="Podcast Beta", status="joined", requires_sound=True,
             blocked="required sound", warnings="audience_requirement",
             rejects="starts_mid_sentence 3"),
    ])
    text = fmt(st)
    assert EM_DASH not in text
    out = lines_of(text)
    assert (
        "  Podcast Alpha [picked] ready 3, posted 2, rejects: dead_air_first_2s 2, originality_two_layer_share 1"
    ) in out, out
    assert (
        "  Podcast Beta [joined] ready 3, posted 2, requires sound, blocked: required sound, "
        "warning: audience_requirement, rejects: starts_mid_sentence 3"
    ) in out, out


@pytest.mark.parametrize("extra", [{}, {"rejects": ""}])
def test_r6_control_format_status_without_rejects_is_unchanged(world, extra):
    """Control: empty or absent rejects key appends nothing to the campaign line."""
    base = {
        "id": "c1", "title": "Podcast Alpha", "niche": "", "status": "picked", "platforms": ["instagram"],
        "requires_sound": False, "ready": 3, "posted": 2, "posts": 5, "requirements": "", "blocked": "",
    }
    st = overlay(world, post_plan=[], recent_posts=[], campaigns=[dict(base, **extra)])
    out = lines_of(fmt(st))
    assert "  Podcast Alpha [picked] ready 3, posted 2" in out, out
    assert not any("rejects" in ln for ln in out)


def test_r6_report_tick_is_read_only_with_noclip_sources(world, browser, guards):
    world.podcast("cr-a", "Podcast Alpha", status="joined")
    s0 = seed_source_row(world.env, "cr-a", "ep0")
    kv_set(world.env, f"noclip:{s0}", SPEC_REASON)
    kv_set(world.env, f"noclip_meta:{s0}", json.dumps({
        "engine_head": "a" * 40, "ts": REMOTE_NOW.isoformat(),
        "counts": SPEC_COUNTS, "retries": 0,
    }))
    before = world.snapshot()
    browser.reset()

    st = world.tick()

    assert entry_of(st, "cr-a").get("rejects") == "dead_air_first_2s 2, originality_two_layer_share 1, starts_mid_sentence 1"
    assert world.snapshot() == before
    assert not browser.touched and guards.net == [] and guards.proc == []
