"""Shared helpers for the self-improving layer tests (docs/SELF_IMPROVE.md sections 3, 4, 5, 7).

Written from the spec only. Nothing here reads learn.py, selfheal.py or fixer.py.

* Fixed clock: NOW is the only "present" the learn and selfheal tests use (the spec's `now` seams).
* Learning history builder: a fully crossed synthetic post history (settled posts with payouts and views).
* Real git on temp repos: `RealGit` is a GitRunner that can still run `git` although conftest blocks
  subprocess.Popen (the real Popen class is captured at import time). It refuses to touch any path outside
  the test's tmp_path, so a bug can never reach the owner's real checkouts.
* Fake agent and fake test runner for the fixer.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import random
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from conftest import iso, make_campaign

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
EM_DASH = chr(0x2014)
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "selfimprove"
_RealPopen = subprocess.Popen  # conftest replaces subprocess.Popen per test; this stays the real class


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def secrets_list() -> list[str]:
    return json.loads(fixture_text("leaky_secrets.json"))["values"]


# ---------------------------------------------------------------------------------------------------------
# learning history
# ---------------------------------------------------------------------------------------------------------
LENGTHS = {"15-25": 20.0, "25-45": 34.0, "45-75": 58.0}  # bucket -> clip duration in seconds
HOOKS = ["curiosity_gap", "bold_claim", "relatable_pain", "pattern_interrupt", "visual_shock"]
CAPTIONS = ["classic", "beast", "hormozi", "minimal", "karaoke-pop"]
GROUPS = {"contentrewards:cpm": ("contentrewards", "cpm", "cr-a"), "vyro:cpm": ("vyro", "cpm", "vy-b")}
HOUR_BLOCKS = ["night", "morning", "afternoon", "evening"]
HOUR_OF = {"night": 3, "morning": 9, "afternoon": 14, "evening": 19}
LENGTH_PRIOR = {"15-25": 2 / 6, "25-45": 3 / 6, "45-75": 1 / 6}

DEFAULT_BONUS = dict(
    length={"25-45": 1.2},
    hook={"curiosity_gap": 1.0},
    caption={"hormozi": 0.8},
    group={"contentrewards:cpm": 0.8},
    hour={},
)


class History:
    """Inserts settled (or deliberately unsettled) posts with plain SQL. Foreign tables are only written here."""

    def __init__(self, env, now: datetime = NOW):
        self.env, self.conn, self.now = env, env.conn, now
        self._n = 1000

    def _id(self) -> int:
        self._n += 1
        return self._n

    def campaign(self, cid: str, *, source: str = "contentrewards", payout_type: str = "cpm", cpm: float = 3.0,
                 min_views: int = 0, cap: float | None = 200.0, score: float = 7.0, status: str = "open",
                 platform: str = "youtube", niche: str = "general", ends_at: str = "2026-12-31T00:00:00+00:00"):
        c = make_campaign(id=cid, source=source, url=f"https://{source}.example/c/{cid}", platforms=[platform],
                          cpm_by_platform={platform: cpm}, min_views=min_views, max_payout_per_clip=cap,
                          score=score, status=status, ends_at=ends_at,
                          score_factors={"inputs": {"payout_type": payout_type}, "niche": niche})
        self.conn.execute(
            "INSERT OR REPLACE INTO campaigns(id,source,url,json,score,status,fetched_at) VALUES (?,?,?,?,?,?,?)",
            (c.id, c.source, c.url, c.to_json(), score, status, iso(self.now)))
        self.conn.commit()
        return c

    def post(self, campaign_id: str, *, age_h: float | None = None, posted_at: datetime | None = None,
             account: str = "yt1", platform: str = "youtube", duration: float = 32.0, caption: str = "classic",
             hook: str | None = None, views: Any = None, paid: float | None = None, sub_status: str | None = "submitted",
             status: str = "published", clip: bool = True) -> int:
        """One post. `views` is an int (one metrics row at posted_at + 48 h) or a list of (hours_after, views).
        `sub_status=None` writes no submission. `paid` is submissions.paid_usd."""
        if posted_at is None:
            posted_at = self.now - timedelta(hours=96 if age_h is None else age_h)
        n = self._id()
        cid = f"clip-{n}"
        if clip:
            payload = {"id": cid, "campaign_id": campaign_id, "source_sha256": f"sha-{n}", "path": f"/tmp/{cid}.mp4",
                       "duration_s": duration, "caption_preset": caption}
            if hook is not None:
                payload["hook_archetype"] = hook
            self.conn.execute(
                "INSERT INTO clips(id,campaign_id,source_sha256,path,json,score,status,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (cid, campaign_id, f"sha-{n}", payload["path"], json.dumps(payload), 80.0, "posted", iso(posted_at)))
        self.conn.execute(
            "INSERT INTO posts(id,clip_id,account_id,platform,idempotency_key,status,post_url,post_id,verified_public,"
            "short_confirmed,posted_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (n, cid, account, platform, f"key-{n}", status, f"https://www.youtube.com/shorts/s{n}", f"s{n}", 1, 1,
             iso(posted_at) if posted_at else None))
        if sub_status is not None:
            self.conn.execute(
                "INSERT INTO submissions(id,post_id,campaign_id,status,marketplace_ref,submitted_at,paid_usd) "
                "VALUES (?,?,?,?,?,?,?)",
                (f"sub-{n}", n, campaign_id, sub_status, f"ref-{n}", iso(posted_at + timedelta(minutes=5)), paid or 0.0))
        rows = [] if views is None else ([(48, views)] if isinstance(views, int) else list(views))
        for hours_after, v in rows:
            self.conn.execute("INSERT INTO metrics(post_id,ts,views,likes,comments,source) VALUES (?,?,?,?,?,?)",
                              (n, iso(posted_at + timedelta(hours=hours_after)), v, 0, 0, "public"))
        self.conn.commit()
        return n

    def event(self, account: str, when: datetime, kind: str = "action_block") -> None:
        self.conn.execute("INSERT INTO account_events(account_id,ts,kind,detail) VALUES (?,?,?,?)",
                          (account, iso(when), kind, "test"))
        self.conn.commit()

    def write_evidence(self, post_id: int, data: dict) -> None:
        d = self.env.cfg.home / "evidence"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{post_id}.json").write_text(json.dumps(data), encoding="utf-8")


def build_effect_history(h: History, *, reps: int = 5, base: float = 0.6, seed: int = 7, **bonus) -> list[dict]:
    """150 settled posts (reps=5): groups(2) x lengths(3) x hooks(5) fully crossed per rep; the caption rotates with
    the rep so it is balanced against every other factor; the hour block depends only on the rep. Each post's dollar
    value is base + the bonuses of its arms + small deterministic jitter. Half the posts carry a recorded payout
    (submission paid), half only a public view count (value comes from track.estimate_usd at cpm 3.0, fee 10%).
    Ages are 4 to 12 days (settled, none final by age)."""
    b = {**DEFAULT_BONUS, **bonus}
    rng = random.Random(seed)
    for g, (source, ptype, cid) in GROUPS.items():
        h.campaign(cid, source=source, payout_type=ptype, score=7.0 if source == "contentrewards" else 6.0)
    rows: list[dict] = []
    idx = 0
    for rep in range(reps):
        block = HOUR_BLOCKS[rep % 4]
        for g, (_s, _p, cid) in GROUPS.items():
            for length, dur in LENGTHS.items():
                for hi, hook in enumerate(HOOKS):
                    caption = CAPTIONS[(hi + rep) % 5]
                    value = (base + b["length"].get(length, 0) + b["hook"].get(hook, 0) + b["caption"].get(caption, 0)
                             + b["group"].get(g, 0) + b["hour"].get(block, 0) + rng.uniform(-0.25, 0.25))
                    value = round(max(value, 0.05), 2)
                    day = 4 + (idx % 9)
                    when = (h.now - timedelta(days=day)).replace(hour=HOUR_OF[block], minute=10, second=0, microsecond=0)
                    kw: dict[str, Any] = dict(posted_at=when, duration=dur, caption=caption, hook=hook)
                    if idx % 2 == 0:
                        kw.update(paid=value, sub_status="paid")
                    else:
                        kw.update(views=int(round(value / (3.0 * 0.9) * 1000)), sub_status="submitted")
                    pid = h.post(cid, **kw)
                    rows.append(dict(post_id=pid, group=g, length=length, hook=hook, caption=caption, hour=block,
                                     value=value, posted_at=when))
                    idx += 1
    return rows


def read_policy(conn) -> dict[str, str]:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM learn_policy")}


def policy_rows(conn) -> list[tuple]:
    return [tuple(r) for r in conn.execute("SELECT key, value, updated_at FROM learn_policy ORDER BY key")]


def change_lines(conn) -> list[str]:
    return [r["line"] for r in conn.execute("SELECT line FROM learn_changes ORDER BY id")]


def foreign_snapshot(conn) -> dict[str, list[tuple]]:
    out = {}
    for t in ("posts", "clips", "campaigns", "submissions", "metrics", "account_events", "kv"):
        out[t] = sorted(tuple(r) for r in conn.execute(f"SELECT * FROM {t}"))
    return out


def set_learn_settings(env, **kw) -> None:
    env.cfg.settings = {**(env.cfg.settings or {}), "learn": dict(kw)}


# ---------------------------------------------------------------------------------------------------------
# real git on temp repos
# ---------------------------------------------------------------------------------------------------------
@dataclasses.dataclass
class GitCall:
    args: tuple[str, ...]
    cwd: Path

    @property
    def verb(self) -> str:
        a = list(self.args)
        while a and a[0] in ("-C", "-c"):
            a = a[2:]
        return a[0] if a else ""

    def targets(self) -> list[Path]:
        out = [self.cwd]
        a = list(self.args)
        for i, x in enumerate(a):
            if x == "-C" and i + 1 < len(a):
                out.append(Path(a[i + 1]))
        return out


class RealGit:
    """A GitRunner (args, cwd, timeout_s) -> CompletedProcess that runs the real git, only under `allowed_root`."""

    def __init__(self, allowed_root: Path, *, identity: bool = False, env_extra: Mapping[str, str] | None = None):
        self.allowed = Path(allowed_root).resolve()
        self.calls: list[GitCall] = []
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.allowed / "fakehome"),
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
               "LC_ALL": "C"}
        if identity:
            env.update(GIT_AUTHOR_NAME="Setup", GIT_AUTHOR_EMAIL="setup@example.test",
                       GIT_COMMITTER_NAME="Setup", GIT_COMMITTER_EMAIL="setup@example.test")
        env.update(env_extra or {})
        self.env = env

    def __call__(self, args: Sequence[str], cwd: Path, timeout_s: int = 60) -> subprocess.CompletedProcess:
        argv = [str(a) for a in args]
        if not argv or Path(argv[0]).name not in ("git", "git.exe"):
            argv.insert(0, "git")
        call = GitCall(tuple(argv[1:]), Path(cwd))
        for target in call.targets():
            resolved = Path(target).resolve()
            if self.allowed != resolved and self.allowed not in resolved.parents:
                raise AssertionError(f"test guard: git was pointed outside the temp dir: {target}")
        self.calls.append(call)
        proc = _RealPopen(argv, cwd=str(cwd), env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            out, err = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)

    def calls_with(self, verb: str) -> list[GitCall]:
        return [c for c in self.calls if c.verb == verb]


def git(runner: RealGit, repo: Path | str, *args: str, check: bool = True) -> str:
    cp = runner(list(args), Path(repo))
    if check and cp.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed in {repo}: {cp.stderr}")
    return cp.stdout.strip()


INSTAGRAM_PY = '''"""Instagram driver (test copy)."""
SHARE_SELECTOR = 'button[aria-label="Share"]'


def _click_share(page):
    page.click(SHARE_SELECTOR)
    return True


def _next(page):
    page.click('div[role="button"]:has-text("Next")')
'''

BROWSER_PY = '''"""Browser helpers (test copy)."""
RETRIES = 3
'''

PACING_PY = '''"""Pacing (test copy)."""
HARD_MAX_PER_DAY = 4
MIN_GAP_ACCOUNT_MIN = 180
'''

LOOP_PY = '''"""Loop (test copy)."""
SUBMIT_WINDOW_MIN = 30
MAX_FAILS = 3
LABEL = "loop"


def post_stage(conn, cfg):
    gap = 15
    return gap


def join_stage(conn, cfg, campaign_id):
    status = "picked"
    name = campaign_id
    return status, name


def _apply_join_result(conn, cfg, camp, res):
    status = getattr(res, "status", "failed_safe")
    return status


def submit_stage(conn, cfg):
    window = 30
    return window
'''

BASE_FILES = {
    "src/autoclip/post/instagram.py": INSTAGRAM_PY,
    "src/autoclip/post/youtube.py": "def upload():\n    return 'yt'\n",
    "src/autoclip/post/browser.py": BROWSER_PY,
    "src/autoclip/post/pacing.py": PACING_PY,
    "src/autoclip/loop.py": LOOP_PY,
    "src/autoclip/config.py": "TARGET = 334\n",
    "src/autoclip/db.py": "SCHEMA = ''\n",
    "src/autoclip/scout/scoring.py": "GATE = 1\n",
    "src/autoclip/scout/base.py": "BASE = 1\n",
    "src/autoclip/niche.py": "LANES = ()\n",
    "src/autoclip/notify.py": "TOAST = 1\n",
    "src/autoclip/learn.py": "LEARN = 1\n",
    "src/autoclip/selfheal.py": "HEAL = 1\n",
    "src/autoclip/fixer.py": "FIX = 1\n",
    "src/autoclip/cli_fixes.py": "CLI = 1\n",
    "pyproject.toml": '[project]\nname = "autoclip"\n',
    "uv.lock": "version = 1\n",
    "docs/SELF_IMPROVE.md": "# spec\n",
    "tests/test_smoke.py": "def test_ok():\n    assert True\n",
    ".github/workflows/ci.yml": "name: ci\n",
    "accounts.yaml": "accounts: []\n",
    "accounts.yaml.example": "accounts: []\n",
    ".env": "KEY=1\n",
    "prod.env.local": "KEY=2\n",
    "certs/server.pem": "pem\n",
    "keys/id.key": "key\n",
    "README.md": "# repo\n",
}


def write_files(root: Path, files: Mapping[str, str], prefix: str = "") -> None:
    for rel, text in files.items():
        p = Path(root) / prefix / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


class GitWorld:
    """A live checkout (branch `deploy`) with a private bare remote and a second, public-looking bare remote.

    Layout inside the live repo is the nested one of the ops repo: `autoclip/src/autoclip/...` (the package
    folder sits inside the repo root next to other folders)."""

    def __init__(self, tmp_path: Path, files: Mapping[str, str] | None = None, prefix: str = "autoclip/"):
        self.tmp = Path(tmp_path)
        self.setup = RealGit(self.tmp, identity=True)
        self.bare = self.tmp / "private.git"
        self.public = self.tmp / "public.git"
        self.live = self.tmp / "live"
        self.prefix = prefix
        self.url_prefix = (self.tmp / "private").resolve().as_uri()
        self.bare_url = self.bare.resolve().as_uri()
        self.files = dict(files if files is not None else BASE_FILES)
        for bare in (self.bare, self.public):
            git(self.setup, self.tmp, "init", "--bare", "-b", "deploy", str(bare))
        self.live.mkdir()
        git(self.setup, self.live, "init", "-b", "deploy")
        write_files(self.live, self.files, prefix)
        git(self.setup, self.live, "add", "-A")
        git(self.setup, self.live, "commit", "-m", "base")
        git(self.setup, self.live, "remote", "add", "private", self.bare_url)
        git(self.setup, self.live, "remote", "add", "origin", self.public.resolve().as_uri())
        git(self.setup, self.live, "push", "private", "deploy")
        self.base_sha = git(self.setup, self.live, "rev-parse", "deploy")

    # -- helpers used by tests
    def rev(self, ref: str, repo: Path | None = None) -> str:
        return git(self.setup, repo or self.live, "rev-parse", ref)

    def has_ref(self, ref: str, repo: Path | None = None) -> bool:
        return git(self.setup, repo or self.live, "rev-parse", "--verify", "--quiet", ref, check=False) != ""

    def remote_ref(self, branch: str) -> str:
        return git(self.setup, self.bare, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False)

    def commit_file(self, repo: Path, rel: str, text: str, msg: str = "change") -> str:
        p = Path(repo) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        git(self.setup, repo, "add", "-A")
        git(self.setup, repo, "commit", "-m", msg)
        return git(self.setup, repo, "rev-parse", "HEAD")

    def clone(self, name: str) -> Path:
        dest = self.tmp / name
        git(self.setup, self.tmp, "clone", "-b", "deploy", self.bare_url, str(dest))
        return dest

    def set_repo_identity(self, name="Repo Owner", email="owner@repo.test") -> None:
        git(self.setup, self.live, "config", "user.name", name)
        git(self.setup, self.live, "config", "user.email", email)

    def snapshot(self) -> dict:
        files = {}
        for p in sorted(self.live.rglob("*")):
            if ".git" in p.relative_to(self.live).parts or not p.is_file():
                continue
            files[str(p.relative_to(self.live))] = hashlib.sha256(p.read_bytes()).hexdigest()
        return {"head": self.rev("HEAD"), "branch": git(self.setup, self.live, "rev-parse", "--abbrev-ref", "HEAD"),
                "index": git(self.setup, self.live, "ls-files", "-s"),
                "status": git(self.setup, self.live, "status", "--porcelain"), "files": files,
                "deploy": self.rev("deploy")}

    def settings(self, *, remote: str = "private", prefixes: Sequence[str] | None = None, **selfheal_extra) -> dict:
        sh = {"enabled": True,
              "private_url_prefixes": list(prefixes if prefixes is not None else [self.url_prefix]),
              "repos": {
                  "autoclip": {"root": str(self.live), "base_branch": "deploy", "push_remote": remote,
                               "test_cmd": ["uv", "run", "pytest", "-q"], "test_cwd": "autoclip"},
                  "publikclip": {"root": str(self.tmp / "no-publikclip-checkout"), "base_branch": "autoclip",
                                 "push_remote": "private", "test_cmd": ["uv", "run", "pytest", "-q"],
                                 "test_cwd": "pipeline"}}}
        sh.update(selfheal_extra)
        return {"selfheal": sh}


def patch_repo(tmp_path: Path, *, layout: str = "", base: Mapping[str, str] | None = None,
               edits: Mapping[str, str | None] | None = None) -> tuple[Path, str, str, RealGit]:
    """A temp repo with a base commit and one patch commit. `edits` maps repo-relative path -> new text (None deletes).
    `layout` is "" (flat) or "autoclip/" (the package folder inside the repo). Returns (root, base_sha, head_sha, git)."""
    g = RealGit(tmp_path, identity=True)
    root = Path(tmp_path) / "patchrepo"
    root.mkdir()
    git(g, root, "init", "-b", "deploy")
    write_files(root, dict(base if base is not None else BASE_FILES), layout)
    git(g, root, "add", "-A")
    git(g, root, "commit", "-m", "base")
    base_sha = git(g, root, "rev-parse", "HEAD")
    for rel, text in (edits or {}).items():
        p = root / layout / rel
        if text is None:
            p.unlink()
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
    git(g, root, "add", "-A")
    git(g, root, "commit", "-m", "patch")
    return root, base_sha, git(g, root, "rev-parse", "HEAD"), g


# ---------------------------------------------------------------------------------------------------------
# fakes for the fixer
# ---------------------------------------------------------------------------------------------------------
@dataclasses.dataclass
class FakeAgentResult:
    ok: bool
    summary: str = "done"
    log_path: Path | None = None


@dataclasses.dataclass
class FakeTestResult:
    __test__ = False
    exit_code: int
    summary: str = "412 passed in 91.3s"
    collected: int = 412


class FakeAgent:
    """AgentRunner: applies `edits` ({path relative to cwd: new text}) and returns `result`. Records every call."""

    def __init__(self, edits: Mapping[str, str] | None = None, *, ok: bool = True, summary: str = "patched",
                 raises: BaseException | None = None):
        self.edits = dict(edits or {})
        self.ok, self.summary, self.raises = ok, summary, raises
        self.calls: list[dict] = []

    def run(self, prompt: str, cwd: Path, timeout_s: int, env: Mapping[str, str]):
        self.calls.append(dict(prompt=prompt, cwd=Path(cwd), timeout_s=timeout_s, env=dict(env)))
        if self.raises is not None:
            raise self.raises
        for rel, text in self.edits.items():
            p = Path(cwd) / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        return FakeAgentResult(self.ok, self.summary, None)


class FakeTests:
    """TestRunner: returns the queued results in order (the last one repeats). Records cwd and the file state seen."""

    def __init__(self, *results: FakeTestResult, probe: str | None = None):
        self.results = list(results) or [FakeTestResult(0)]
        self.probe = probe
        self.calls: list[dict] = []

    def run(self, cmd: Sequence[str], cwd: Path, timeout_s: int):
        seen = None
        if self.probe:
            p = Path(cwd) / self.probe
            seen = p.read_text(encoding="utf-8") if p.exists() else None
        self.calls.append(dict(cmd=list(cmd), cwd=Path(cwd), timeout_s=timeout_s, seen=seen))
        i = min(len(self.calls) - 1, len(self.results) - 1)
        return self.results[i]


GREEN = FakeTestResult(0, "412 passed in 91.3s", 412)
RED = FakeTestResult(1, "3 failed, 409 passed in 90.1s", 412)

INSTAGRAM_PATH = "autoclip/src/autoclip/post/instagram.py"
PATCHED_INSTAGRAM = INSTAGRAM_PY.replace("""'button[aria-label="Share"]'""", """'div[role="button"]:has-text("Share")'""")
AGENT_EDIT = {INSTAGRAM_PATH: PATCHED_INSTAGRAM}


# ---------------------------------------------------------------------------------------------------------
# self-heal helpers
# ---------------------------------------------------------------------------------------------------------
def raised(fn: Callable, *a, **k) -> BaseException:
    """Call `fn` and return the exception it raised (with its traceback attached)."""
    try:
        fn(*a, **k)
    except BaseException as e:  # noqa: BLE001
        return e
    raise AssertionError("expected an exception")


def autoclip_type_error() -> BaseException:
    """A real unknown failure raised inside autoclip code: track.parse_youtube_views(None) raises TypeError."""
    from autoclip import track

    return raised(track.parse_youtube_views, None)


def autoclip_type_error_other_frame() -> BaseException:
    """Same exception type and message as above but from a different autoclip function (different top frame)."""
    from autoclip import track

    return raised(track.parse_instagram, None)


def _throw(exc: BaseException):
    raise exc


def step_error(msg: str = "Timeout 30000ms exceeded. waiting for selector \"button[aria-label='Share']\"") -> BaseException:
    from autoclip.post.browser import StepError

    return raised(_throw, StepError(msg))


def capture_n(conn, cfg, n: int, *, stage: str = "post", lane: str | None = "post:instagram", exc=None,
              message: str | None = None, start: datetime = NOW, step: timedelta = timedelta(minutes=5), **kw):
    from autoclip import selfheal

    out = []
    for i in range(n):
        out.append(selfheal.capture(conn, cfg, stage, exc, message=None if exc is not None else message,
                                    lane=lane, now=start + i * step, **kw))
    return out


def sig_row(conn, sig: str) -> dict | None:
    r = conn.execute("SELECT * FROM fix_signatures WHERE sig=?", (sig,)).fetchone()
    return dict(r) if r else None


def set_status(conn, sig: str, status: str, **cols) -> None:
    sets = ", ".join(["status=?"] + [f"{k}=?" for k in cols])
    conn.execute(f"UPDATE fix_signatures SET {sets} WHERE sig=?", (status, *cols.values(), sig))
    conn.commit()


def insert_signature(conn, sig: str, *, lane: str = "post:instagram", stage: str = "post", status: str = "open",
                     count: int = 1, cycle: int = 1, last_seen: datetime = NOW, muted_at: datetime | None = None,
                     repo: str = "autoclip") -> None:
    conn.execute(
        "INSERT INTO fix_signatures(sig,stage,lane,error_type,error_norm,top_frame,classification,repo,status,count,"
        "cycle,first_seen,last_seen,muted_at,bundle_id,note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (sig, stage, lane, "TimeoutError", "timeout <n>ms exceeded", "", "selector", repo, status, count, cycle,
         iso(last_seen), iso(last_seen), iso(muted_at) if muted_at else None, None, None))
    conn.commit()


def needs_you_text(cfg) -> str:
    p = cfg.logs_dir / "needs-you.md"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def all_log_text(cfg) -> str:
    out = []
    if cfg.logs_dir.exists():
        for p in sorted(cfg.logs_dir.glob("*.jsonl")):
            out.append(p.read_text(encoding="utf-8"))
    return "\n".join(out)


def read_bundle(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def sha256_file(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def package_file(rel: str) -> Path:
    import autoclip

    return Path(autoclip.__file__).resolve().parent / rel


# ---------------------------------------------------------------------------------------------------------
# a whole fixer world: env + live repo + private remote + a muted signature
# ---------------------------------------------------------------------------------------------------------
class FixWorld:
    """Everything `fixer.run` needs, wired to temp dirs. `git` is a plain RealGit (no author identity in its
    environment: the fixer has to bring its own, or use the repo's)."""

    def __init__(self, tmp_path: Path, env, *, repo_identity: bool = True, **settings_kw):
        self.tmp, self.env = Path(tmp_path), env
        self.gw = GitWorld(tmp_path)
        if repo_identity:
            self.gw.set_repo_identity()
        env.cfg.settings = self.gw.settings(**settings_kw)
        # without a repo identity, forbid git from guessing one from the machine (user.useConfigOnly)
        extra = {} if repo_identity else {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.useConfigOnly",
                                          "GIT_CONFIG_VALUE_0": "true"}
        self.git = RealGit(tmp_path, env_extra=extra)
        self.agent: FakeAgent | None = None
        self.tests: FakeTests | None = None
        self.now = NOW + timedelta(hours=1)

    @property
    def conn(self):
        return self.env.conn

    @property
    def cfg(self):
        return self.env.cfg

    def mute(self, *, exc=None, message: str | None = None, lane: str = "post:instagram", stage: str = "post",
             start: datetime = NOW, evidence_dir=None) -> str:
        """`max_attempts` identical captures (3 unless the world's settings say otherwise): the lane is muted.
        Returns the signature."""
        if exc is None and message is None:
            exc = autoclip_type_error()
        n = int(((self.cfg.settings or {}).get("selfheal") or {}).get("max_attempts", 3))
        res = capture_n(self.conn, self.cfg, n, stage=stage, lane=lane, exc=exc, message=message, start=start,
                        evidence_dir=evidence_dir)
        assert res[-1].status == "muted", res
        return res[0].sig

    def run(self, sig: str | None = None, *, agent=None, tests=None, **kw):
        from autoclip import fixer

        self.agent = agent if agent is not None else FakeAgent(AGENT_EDIT)
        self.tests = tests if tests is not None else FakeTests(GREEN, probe="src/autoclip/post/instagram.py")
        kw.setdefault("now", self.now)
        return fixer.run(self.conn, self.cfg, sig=sig, agent=self.agent, git=self.git, tests=self.tests, **kw)

    def ready(self, **mute_kw) -> tuple[str, Any]:
        sig = self.mute(**mute_kw)
        (out,) = self.run(sig)
        assert out.status == "ready", out
        return sig, out

    def attempts(self, sig: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM fix_attempts WHERE sig=? ORDER BY id", (sig,))]

    def promotions(self, sig: str | None = None) -> list[dict]:
        q, a = ("SELECT * FROM fix_promotions WHERE sig=?", (sig,)) if sig else ("SELECT * FROM fix_promotions", ())
        return [dict(r) for r in self.conn.execute(q + " ORDER BY id", a)]

    def work_dir(self, sig: str) -> Path:
        return self.env.home / "fixes" / "work" / sig
