"""Specification tests for RULE RD2 (other computer refresh on replaced status branches).

Written from RULE RD2 and the public signature of autoclip.other_computer.fetch_from_git only.
Uses real local bare git repositories and real git subprocesses (no fake git runner, zero network).
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from hypothesis import HealthCheck, Phase, given, seed, settings
from hypothesis import strategies as st

from autoclip import config, other_computer

HYP = settings(
    max_examples=6,
    deadline=None,
    derandomize=True,
    database=None,
    phases=[Phase.explicit, Phase.generate],
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

_BRANCH_NAMES = st.sampled_from(["status", "main", "bot-status", "other_pc", "remote/status"])
_HANDLE = st.from_regex(r"[a-z][a-z0-9_]{2,14}", fullmatch=True)
_PLATFORM = st.sampled_from(["youtube", "tiktok", "instagram"])


@pytest.fixture(autouse=True)
def guards(monkeypatch):
    """Keep network sockets strictly blocked while allowing real local git subprocesses."""
    def _block_net(*_a, **_k):
        raise OSError("network is blocked in the autoclip test suite")

    monkeypatch.setattr(socket.socket, "connect", _block_net)
    monkeypatch.setattr(socket, "create_connection", _block_net)
    monkeypatch.setattr(socket, "getaddrinfo", _block_net)
    return None


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_AUTHOR_NAME"] = "RD2 Test Publisher"
    env["GIT_AUTHOR_EMAIL"] = "rd2-test@local.invalid"
    env["GIT_COMMITTER_NAME"] = "RD2 Test Publisher"
    env["GIT_COMMITTER_EMAIL"] = "rd2-test@local.invalid"
    return env


def _run_git(argv: list[str], cwd: Path) -> str:
    res = subprocess.run(
        ["git", "-c", "core.fsync=none", *argv],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=_git_env(),
        timeout=30,
    )
    assert res.returncode == 0, f"git {' '.join(argv)} failed: {res.stderr}"
    return res.stdout.strip()


def _make_cfg(home: Path) -> config.Config:
    home.mkdir(parents=True, exist_ok=True)
    (home / "accounts.yaml").write_text(
        yaml.safe_dump({"accounts": []}, sort_keys=False), encoding="utf-8"
    )
    return config.load(home)


def _init_bare_remote(bare_dir: Path, branch: str) -> Path:
    bare_dir.mkdir(parents=True, exist_ok=True)
    _run_git(["init", "--bare", "--template=", "-b", branch], bare_dir)
    return bare_dir


def _force_push_new_root(
    work_dir: Path,
    bare_repo: Path,
    branch: str,
    payload: dict,
    *,
    commit_msg: str,
) -> str:
    """Create a brand-new unrelated root commit and force-push it to replace `branch`."""
    work_dir.mkdir(parents=True, exist_ok=True)
    _run_git(["init", "--template=", "-b", branch], work_dir)
    (work_dir / "status.json").write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    _run_git(["add", "status.json"], work_dir)
    _run_git(["commit", "-m", commit_msg], work_dir)
    parents_line = _run_git(["rev-list", "--parents", "-n", "1", "HEAD"], work_dir)
    tokens = parents_line.split()
    assert len(tokens) == 1, f"expected root commit with 0 parents, got: {parents_line}"
    sha = tokens[0]
    _run_git(["push", "--force", str(bare_repo), f"HEAD:refs/heads/{branch}"], work_dir)
    return sha


def _assert_not_fast_forward(bare_repo: Path, old_sha: str, new_sha: str) -> None:
    assert new_sha != old_sha
    res = subprocess.run(
        ["git", "merge-base", "--is-ancestor", old_sha, new_sha],
        cwd=str(bare_repo),
        capture_output=True,
        text=True,
        env=_git_env(),
        timeout=30,
    )
    assert res.returncode != 0, f"{old_sha} should not be an ancestor of replaced root {new_sha}"


def _build_publish_payload(index: int, accounts_spec: list[tuple[str, str, bool]], views_list: list[int]) -> dict:
    base_time = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc) + timedelta(minutes=5 * index)
    accounts = [
        {
            "account": f"acct_{index}_{j}",
            "platform": plat,
            "handle": h,
            "active": True,
            "posting": posting,
        }
        for j, (plat, h, posting) in enumerate(accounts_spec)
    ]
    posts = [
        {
            "account": accounts[j % len(accounts)]["account"] if accounts else f"acct_{index}_0",
            "platform": accounts[j % len(accounts)]["platform"] if accounts else "tiktok",
            "url": f"https://www.tiktok.com/@creator/video/{7400000000000000000 + index * 100 + j}",
            "views": v,
        }
        for j, v in enumerate(views_list)
    ]
    return {
        "publish_seq": index,
        "time": base_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "accounts": accounts,
        "posts": posts,
    }


_PUBLISH_SPEC = st.tuples(
    st.lists(st.tuples(_PLATFORM, _HANDLE, st.booleans()), min_size=0, max_size=3),
    st.lists(st.integers(min_value=0, max_value=500000), min_size=0, max_size=3),
)


@HYP
@seed(202612284)
@given(
    branch=_BRANCH_NAMES,
    specs=st.lists(_PUBLISH_SPEC, min_size=2, max_size=4),
)
def test_rd2_fetch_from_git_across_replaced_root_branch_sequence(tmp_path_factory, branch, specs):
    """RD2: Every fetch after each force-pushed new-root publish returns that publish's data
    and no error, reusing the same cache folder under cfg.home."""
    root = tmp_path_factory.mktemp("rd2-seq")
    cfg = _make_cfg(root / "home")
    bare_repo = _init_bare_remote(root / "remote.git", branch)

    prev_sha: str | None = None
    for i, (accounts_spec, views_list) in enumerate(specs):
        payload = _build_publish_payload(i, accounts_spec, views_list)
        sha = _force_push_new_root(
            root / f"pub_{i}",
            bare_repo,
            branch,
            payload,
            commit_msg=f"publish {i}",
        )
        if prev_sha is not None:
            _assert_not_fast_forward(bare_repo, prev_sha, sha)
        prev_sha = sha

        doc, err = other_computer.fetch_from_git(cfg, str(bare_repo), branch)
        assert err is None, f"publish {i} (n={len(specs)}, branch={branch}) returned error: {err}"
        assert doc == payload, f"publish {i} returned stale or mismatched data: {doc!r} != {payload!r}"


def test_rd2_replaced_branch_reuses_same_cache_folder_and_handles_shrinking_history(tmp_path):
    """RD2: Multi-commit branch replaced by unrelated root commits reuses one cache folder
    and returns each publish's exact status.json with err=None."""
    branch = "status"
    cfg = _make_cfg(tmp_path / "home")
    bare_repo = _init_bare_remote(tmp_path / "remote.git", branch)

    # Publish 0: two-commit history on the branch.
    work0 = tmp_path / "pub_0"
    work0.mkdir()
    _run_git(["init", "--template=", "-b", branch], work0)
    (work0 / "status.json").write_text(json.dumps({"publish_seq": -1, "accounts": [], "posts": []}), encoding="utf-8")
    _run_git(["add", "status.json"], work0)
    _run_git(["commit", "-m", "seed"], work0)
    payload0 = _build_publish_payload(0, [("tiktok", "alpha_acct", True), ("youtube", "beta_yt", False)], [100, 250])
    (work0 / "status.json").write_text(json.dumps(payload0, sort_keys=True), encoding="utf-8")
    _run_git(["add", "status.json"], work0)
    _run_git(["commit", "-m", "publish 0"], work0)
    sha0 = _run_git(["rev-parse", "HEAD"], work0)
    _run_git(["push", "--force", str(bare_repo), f"HEAD:refs/heads/{branch}"], work0)

    doc0, err0 = other_computer.fetch_from_git(cfg, str(bare_repo), branch)
    assert err0 is None
    assert doc0 == payload0

    # Record cache directories created under cfg.home after the first fetch.
    first_top_level = {p.name: p.stat().st_ino for p in cfg.home.iterdir() if p.is_dir()}
    assert first_top_level, "expected fetch_from_git to create a cache folder under cfg.home"

    # Subsequent publishes: each replaces the branch with a brand-new root commit (non-fast-forward).
    subsequent = [
        _build_publish_payload(1, [("instagram", "gamma_ig", True)], [9999]),
        _build_publish_payload(2, [], []),
        _build_publish_payload(3, [("tiktok", "delta_tt", True)], [42, 84, 126]),
    ]
    prev_sha = sha0
    for idx, payload in enumerate(subsequent, start=1):
        sha = _force_push_new_root(
            tmp_path / f"pub_{idx}",
            bare_repo,
            branch,
            payload,
            commit_msg=f"replace root {idx}",
        )
        _assert_not_fast_forward(bare_repo, prev_sha, sha)
        prev_sha = sha

        doc, err = other_computer.fetch_from_git(cfg, str(bare_repo), branch)
        assert err is None, f"replace root {idx} failed with error: {err}"
        assert doc == payload

        # Confirm the exact same cache folder under cfg.home is reused (same names and inodes).
        current_top_level = {p.name: p.stat().st_ino for p in cfg.home.iterdir() if p.is_dir()}
        assert current_top_level == first_top_level
