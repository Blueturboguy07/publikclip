"""Pull clash (docs/INVARIANTS.md, PC1). Written from the rule text and the public contract only.

PC1: let r1, r2, ... be the results of repeated `git pull --ff-only` calls, and clash(r) hold when r failed and git's
text says "Cannot fast-forward to multiple branches" (upper or lower case). `selfupdate.pull_ff(call)` makes
n = min({i : not clash(ri)} + {3}) calls and returns rn unchanged. An exception of `call` passes through. The remote
desk tick and the self-update (`pull_all`) both pull through it.

Public names used: selfupdate.pull_ff(call), selfupdate.pull_all(cfg, git=..., run_cmd=...), remote.tick (through the
`desk` helper of test_remote). The real git tests make a real clash: a reference-transaction hook adds a second
for-merge line for main to FETCH_HEAD while git's own fetch is running, as a second fetch in the same repo would.
"""
from __future__ import annotations

import itertools
import json
import shlex
import subprocess
from pathlib import Path

import pytest
from hypothesis import given, seed, settings
from hypothesis import strategies as st

from test_hardening import errors_text
from test_remote import Desk, World as DeskWorld, cmd, desk, values_of_key  # noqa: F401  (desk is a fixture)
from test_selfupdate import (FakeGit, World, env, g, guarded_git, run_cmd_ok, set_repos,  # noqa: F401
                             sh_git, temp_repo_dirs)

PHRASE = "Cannot fast-forward to multiple branches"
SPELLINGS = [
    PHRASE,
    PHRASE.lower(),
    PHRASE.upper(),
    "cANNOT FAST-FORWARD TO MULTIPLE BRANCHES",
    "Cannot Fast-Forward To Multiple Branches",
]
CLASH = (128, "", f"fatal: {PHRASE}.\n")
OK = (0, "Updating 1111111..2222222\nFast-forward\n", "")
NEW_SHA_NOISE = "From example.invalid:r\n   1111111..2222222  main -> origin/main\n"
OTHER_FAILURES = [
    (1, "", "fatal: Not possible to fast-forward, aborting.\n"),
    (128, "", "fatal: unable to access 'https://example.invalid/r.git/': Could not resolve host\n"),
    (1, "", "error: Your local changes to the following files would be overwritten by merge:\n\tREADME.md\n"),
    (128, "", "fatal: Cannot fast-forward your working tree.\n"),
    (128, "", "fatal: Cannot merge multiple branches into empty head.\n"),
    (128, "", ""),
]
TIMEOUT = (124, "", "timed out after 60s")


class Script:
    """A `call` that plays a fixed list of outcomes. A call past the end of the list fails the test."""

    def __init__(self, items) -> None:
        self.items = list(items)
        self.calls = 0

    def __call__(self):
        assert self.calls < len(self.items), f"call number {self.calls + 1} was not expected"
        item = self.items[self.calls]
        self.calls += 1
        if isinstance(item, BaseException):
            raise item
        return item


def pull_ff(call):
    from autoclip import selfupdate

    return selfupdate.pull_ff(call)


# ================================================================================================================
# examples
# ================================================================================================================
@pytest.mark.parametrize("result", [OK, (0, "Already up to date.\n", ""), TIMEOUT, *OTHER_FAILURES])
def test_a_result_that_is_not_a_clash_is_returned_after_one_call(result):
    call = Script([result, OK, OK])
    assert pull_ff(call) == result
    assert call.calls == 1


@pytest.mark.parametrize("stream", ["out", "err"])
def test_a_successful_pull_that_mentions_the_phrase_is_not_repeated(stream):
    text = f"note: {PHRASE}\n"
    result = (0, text, "") if stream == "out" else (0, "Already up to date.\n", text)
    call = Script([result, OK, OK])
    assert pull_ff(call) == result
    assert call.calls == 1


@pytest.mark.parametrize("stream", ["out", "err"])
@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("rc", [1, 128, -9])  # -9: git ended by a signal, a failure too
def test_one_clash_is_tried_again_and_the_second_result_is_returned(rc, spelling, stream):
    text = NEW_SHA_NOISE + f"fatal: {spelling}.\n"
    clash = (rc, text, "") if stream == "out" else (rc, "", text)
    call = Script([clash, OK, OK])
    assert pull_ff(call) == OK
    assert call.calls == 2


def test_two_clashes_then_success_takes_three_calls():
    call = Script([CLASH, CLASH, OK, OK])
    assert pull_ff(call) == OK
    assert call.calls == 3


def test_a_lasting_clash_stops_after_three_calls_and_returns_the_third_result():
    third = (1, "third", f"fatal: {PHRASE}. (third)\n")
    call = Script([CLASH, CLASH, third, OK])
    assert pull_ff(call) == third
    assert call.calls == 3


@pytest.mark.parametrize("after", [*OTHER_FAILURES, TIMEOUT])
def test_another_failure_after_a_clash_is_returned_and_not_repeated(after):
    call = Script([CLASH, after, OK])
    assert pull_ff(call) == after
    assert call.calls == 2


@pytest.mark.parametrize("clashes", [0, 1, 2])
@pytest.mark.parametrize("error", [OSError("git is not installed"), subprocess.TimeoutExpired(["git", "pull"], 60)],
                         ids=["oserror", "timeout"])
def test_an_exception_of_the_call_passes_through(clashes, error):
    call = Script([CLASH] * clashes + [error, OK])
    with pytest.raises(type(error)) as caught:
        pull_ff(call)
    assert caught.value is error
    assert call.calls == clashes + 1


# ================================================================================================================
# PC1: every sequence of kinds, then generated ones
# ================================================================================================================
def check_pc1(items, is_clash) -> None:
    """`items[i]` is a result or an exception, `is_clash[i]` says whether it is a clash."""
    n = next((i for i in range(1, 4) if not is_clash[i - 1]), 3)
    call = Script(items[:n])  # any call after the n-th fails inside Script
    if isinstance(items[n - 1], BaseException):
        with pytest.raises(type(items[n - 1])) as caught:
            pull_ff(call)
        assert caught.value is items[n - 1]
    else:
        assert pull_ff(call) == items[n - 1]
    assert call.calls == n


def test_PC1_every_sequence_of_three_kinds():
    kinds = [(OK, False), (CLASH, True), ((1, f"{PHRASE.upper()}", ""), True), (OTHER_FAILURES[0], False),
             (TIMEOUT, False), (OSError("boom"), False)]
    for combo in itertools.product(kinds, repeat=3):
        check_pc1([k[0] for k in combo], [k[1] for k in combo])


@st.composite
def mixed_case(draw, text):
    flags = draw(st.lists(st.booleans(), min_size=len(text), max_size=len(text)))
    return "".join(c.upper() if f else c.lower() for c, f in zip(text, flags))


noise = st.sampled_from(["", "hint: try again\n", NEW_SHA_NOISE, "Already up to date.\n"])


@st.composite
def clashes(draw):
    spelling = draw(st.one_of(st.sampled_from(SPELLINGS), mixed_case(PHRASE)))
    text = draw(noise) + "fatal: " + spelling + draw(st.sampled_from([".", ".\n", ""])) + draw(noise)
    rc = draw(st.sampled_from([1, 128, 255, -1, -9]))
    other = draw(noise)
    result = (rc, text, other) if draw(st.booleans()) else (rc, other, text)
    return result, True


successes = st.builds(lambda out, err: ((0, out, err), False), st.one_of(noise, st.just(f"note: {PHRASE}")),
                      st.one_of(noise, st.just(f"note: {PHRASE.lower()}")))
failures = st.one_of(st.sampled_from(OTHER_FAILURES).map(lambda r: (r, False)),
                     st.builds(lambda rc, a, b: ((rc, a, b), False), st.sampled_from([1, 128, 255]), noise, noise))
timeouts = st.just((TIMEOUT, False))
exceptions = st.sampled_from([OSError, RuntimeError, ValueError, subprocess.SubprocessError]).map(
    lambda t: (t("call failed"), False))
outcomes = st.one_of(clashes(), clashes(), clashes(), successes, failures, timeouts, exceptions)


@seed(20261223)
@settings(max_examples=400, deadline=None, database=None)
@given(seq=st.lists(outcomes, min_size=3, max_size=6))
def test_PC1_property_calls_and_result_follow_the_rule(seq):
    check_pc1([s[0] for s in seq], [s[1] for s in seq])


# ================================================================================================================
# pull_all with a scripted git
# ================================================================================================================
def scripted_pulls(inner, plan: dict):
    """`inner` answers everything except `pull` in the directories of `plan`, which plays that directory's list."""
    scripts = {str(Path(k).resolve()): Script(v) for k, v in plan.items()}
    pulls: dict[str, list] = {k: [] for k in scripts}

    def run(args, cwd):
        where = str(Path(cwd).resolve())
        a = [str(x) for x in args]
        if where in scripts and "pull" in a:
            pulls[where].append(a)
            return scripts[where]()
        return inner(args, cwd)

    run.pulls = lambda repo: pulls[str(Path(repo).resolve())]
    return run


def run_pull_all(env, monkeypatch, tmp_path, *plans):
    from autoclip import selfupdate

    repos = temp_repo_dirs(tmp_path, *"abc"[: len(plans)])
    set_repos(monkeypatch, repos)
    fake = FakeGit()
    for r in repos:
        fake.repo(r)
    git = scripted_pulls(fake, dict(zip(repos, plans)))
    results = selfupdate.pull_all(env.cfg, git=git, run_cmd=run_cmd_ok([]))
    assert [Path(p).resolve() for p, _, _ in results] == [r.resolve() for r in repos]
    return results, git, repos


@pytest.mark.parametrize("clashes_first", [1, 2])
def test_pull_all_a_clash_that_clears_is_a_good_pull(env, monkeypatch, tmp_path, clashes_first):
    results, git, (repo,) = run_pull_all(env, monkeypatch, tmp_path, [CLASH] * clashes_first + [OK])
    ((_, ok, text),) = results
    assert ok is True
    assert "multiple branches" not in text.lower()
    assert len(git.pulls(repo)) == clashes_first + 1
    assert all("--ff-only" in a for a in git.pulls(repo))


def test_pull_all_a_lasting_clash_is_reported_as_a_failure(env, monkeypatch, tmp_path):
    results, git, (repo,) = run_pull_all(env, monkeypatch, tmp_path, [CLASH, CLASH, CLASH])
    ((_, ok, text),) = results
    assert ok is False
    assert PHRASE.lower() in text.lower()
    assert len(git.pulls(repo)) == 3


@pytest.mark.parametrize("failure", [*OTHER_FAILURES, TIMEOUT])
def test_pull_all_any_other_failure_is_tried_once_only(env, monkeypatch, tmp_path, failure):
    results, git, (repo,) = run_pull_all(env, monkeypatch, tmp_path, [failure, OK, OK])
    ((_, ok, _text),) = results
    assert ok is False
    assert len(git.pulls(repo)) == 1


def test_pull_all_each_repo_has_its_own_three_tries(env, monkeypatch, tmp_path):
    results, git, (a, b) = run_pull_all(env, monkeypatch, tmp_path, [CLASH, CLASH, CLASH], [CLASH, CLASH, OK])
    assert [ok for _, ok, _ in results] == [False, True]
    assert len(git.pulls(a)) == 3 and len(git.pulls(b)) == 3


# ================================================================================================================
# the remote desk tick with a scripted git
# ================================================================================================================
def desk_tick(desk, *items):
    git = scripted_pulls(desk.git, {desk.ops: list(items)})
    desk.send(cmd("after-pull", "clean"))
    status = desk.tick(git=git)
    assert desk.runner.actions == ["clean"]
    assert len(desk.publish.calls) == 1
    on_disk = json.loads(desk.status_file.read_text())
    assert on_disk["pull"] == status["pull"]
    return status, git.pulls(desk.ops)


def pull_of(status) -> dict:
    (node,) = values_of_key(status, "pull")
    return node


@pytest.mark.parametrize("clashes_first", [1, 2])
def test_tick_a_clash_that_clears_leaves_no_error_in_the_status(desk, clashes_first):
    status, pulls = desk_tick(desk, *[CLASH] * clashes_first, OK)
    assert pull_of(status)["ok"] is True
    assert errors_text(status) == ""
    assert "multiple branches" not in json.dumps(status, default=str).lower()
    assert len(pulls) == clashes_first + 1
    assert all("--ff-only" in a for a in pulls)


def test_tick_a_lasting_clash_is_reported(desk):
    status, pulls = desk_tick(desk, CLASH, CLASH, CLASH)
    assert pull_of(status)["ok"] is False
    assert PHRASE.lower() in errors_text(status).lower()
    assert len(pulls) == 3


@pytest.mark.parametrize("failure", [*OTHER_FAILURES, TIMEOUT])
def test_tick_any_other_failure_is_tried_once_only(desk, failure):
    status, pulls = desk_tick(desk, failure, OK, OK)
    assert pull_of(status)["ok"] is False
    assert errors_text(status)
    assert len(pulls) == 1


def test_tick_a_pull_that_raises_is_tried_once_and_reported(desk):
    status, pulls = desk_tick(desk, OSError("git is not installed"), OK, OK)
    assert pull_of(status)["ok"] is False
    assert "git is not installed" in errors_text(status)
    assert len(pulls) == 1


# ================================================================================================================
# real git, real clash
# ================================================================================================================
def clashing_git(tmp_path: Path, repo: Path, clashes: int):
    """Real git, but the next `clashes` pulls in `repo` meet a second writer of FETCH_HEAD.

    A reference-transaction hook runs inside git's own fetch, at the moment origin/main moves, and appends one more
    for-merge line for main to FETCH_HEAD. Git then reads two branches to merge. So that every pull's fetch has
    something to update, origin/main is put back to where the local branch is just before each pull."""
    left = tmp_path / f"{repo.name}-clashes-left"
    left.write_text(str(clashes))
    hook = repo / ".git" / "hooks" / "reference-transaction"
    hook.parent.mkdir(exist_ok=True)
    q = lambda p: shlex.quote(str(p))  # noqa: E731
    hook.write_text(f"""#!/bin/sh
[ "$1" = committed ] || exit 0
new=""
while read -r old sha ref; do
    [ "$ref" = refs/remotes/origin/main ] && new="$sha"
done
[ -n "$new" ] || exit 0
n=$(cat {q(left)})
[ "$n" -gt 0 ] || exit 0
echo $((n - 1)) > {q(left)}
printf "%s\\t\\tbranch 'main' of %s\\n" "$new" other-fetch >> {q(repo / '.git' / 'FETCH_HEAD')}
""")
    hook.chmod(0o755)
    inner = guarded_git(tmp_path)
    pulls: list[tuple[int, str, str]] = []

    def run(args, cwd):
        a = [str(x) for x in args]
        if "pull" not in a or Path(cwd).resolve() != repo.resolve():
            return inner(args, cwd)
        g(repo, "-c", "core.hooksPath=/dev/null", "update-ref", "refs/remotes/origin/main",
          g(repo, "rev-parse", "HEAD").strip())
        result = inner(args, cwd)
        pulls.append(result)
        return result

    run.pulls = pulls
    return run


def is_clash(result) -> bool:
    return result[0] != 0 and PHRASE.lower() in (result[1] + result[2]).lower()


def test_the_real_git_setup_really_clashes_and_clears_on_the_next_try(tmp_path):
    w = World(tmp_path)
    new = w.push_commit()
    old = w.head()
    git = clashing_git(tmp_path, w.repo, 1)
    first = git(["pull", "--ff-only"], w.repo)
    assert is_clash(first), first
    assert w.head() == old
    second = git(["pull", "--ff-only"], w.repo)
    assert second[0] == 0, second
    assert w.head() == new


@pytest.mark.parametrize("clashes_first", [1, 2, 3, 99])
def test_real_git_pull_all(env, monkeypatch, tmp_path, clashes_first):
    from autoclip import selfupdate

    w = World(tmp_path)
    new = w.push_commit()
    old = w.head()
    set_repos(monkeypatch, [w.repo])
    git = clashing_git(tmp_path, w.repo, clashes_first)

    ((_, ok, text),) = selfupdate.pull_all(env.cfg, git=git, run_cmd=run_cmd_ok([]))

    if clashes_first < 3:
        assert ok is True, text
        assert w.head() == new
        assert [is_clash(r) for r in git.pulls] == [True] * clashes_first + [False]
    else:
        assert ok is False
        assert PHRASE.lower() in text.lower()
        assert w.head() == old
        assert [is_clash(r) for r in git.pulls] == [True] * 3
    assert w.porcelain() == ""


@pytest.mark.parametrize("clashes_first", [1, 99])
def test_real_git_tick(make_env, tmp_path, monkeypatch, clashes_first):
    env_ = make_env()
    ops = DeskWorld(tmp_path, "ops")
    eng = DeskWorld(tmp_path, "eng")
    d = Desk(env_, tmp_path, monkeypatch)
    d.patch_repos(ops.repo, eng.repo)
    new = ops.push_commands([cmd("real-clash", "clean")])
    old = ops.head()
    git = clashing_git(tmp_path, ops.repo, clashes_first)

    status = d.tick(git=git)

    if clashes_first == 1:
        assert pull_of(status)["ok"] is True
        assert errors_text(status) == ""
        assert ops.head() == new
        assert d.runner.actions == ["clean"], "the command that arrived with the pull runs"
        assert [is_clash(r) for r in git.pulls] == [True, False]
    else:
        assert pull_of(status)["ok"] is False
        assert PHRASE.lower() in errors_text(status).lower()
        assert ops.head() == old
        assert d.runner.actions == []
        assert [is_clash(r) for r in git.pulls] == [True] * 3
    assert ops.porcelain().strip() == ""
