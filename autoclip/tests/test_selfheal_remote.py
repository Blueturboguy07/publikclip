"""selfheal.push_allowed: the push allowlist and the Blueturboguy07 denylist (SELF_IMPROVE.md 4.11; acceptance 16).

Real git on temp repos; the decision is made on the remote's URL, never on its name.
"""
from __future__ import annotations

import importlib

import pytest

from selfimprovekit import GitWorld, RealGit, git


@pytest.fixture
def sh():
    return importlib.import_module("autoclip.selfheal")


# ---------------------------------------------------------------------------------------------------------
@pytest.fixture
def pa(tmp_path):
    gw = GitWorld(tmp_path)
    return gw, RealGit(tmp_path)


def test_a_private_remote_inside_the_prefix_is_allowed(sh, pa):
    gw, runner = pa
    assert sh.push_allowed(gw.live, "private", git=runner, prefixes=[gw.url_prefix]) is True


def test_a_remote_named_origin_is_refused_by_its_url_not_its_name(sh, pa):
    gw, runner = pa
    assert sh.push_allowed(gw.live, "origin", git=runner, prefixes=[gw.url_prefix]) is False
    git(gw.setup, gw.live, "remote", "set-url", "origin", gw.bare_url)
    assert sh.push_allowed(gw.live, "origin", git=runner, prefixes=[gw.url_prefix]) is True


@pytest.mark.parametrize("url, prefixes", [
    ("https://github.com/Blueturboguy07/publikclip.git", ["https://github.com/"]),
    ("git@github.com:Blueturboguy07/publikclip.git", ["git@github.com:"]),
    ("https://github.com/exampleowner-stack/Blueturboguy07/x.git", ["https://github.com/exampleowner-stack/"]),
    ("file:///srv/git/Blueturboguy07/clone.git", ["file:///srv/git/"]),
])
def test_a_blueturboguy07_url_is_always_refused_even_when_a_prefix_matches(sh, pa, url, prefixes):
    gw, runner = pa
    git(gw.setup, gw.live, "remote", "set-url", "private", url)
    assert sh.push_allowed(gw.live, "private", git=runner, prefixes=prefixes) is False


@pytest.mark.parametrize("url, expected", [
    ("https://github.com/exampleowner-stack/publikclip-addon.git", True),
    ("git@github.com:exampleowner-stack/publikclip-addon.git", True),
    ("https://github.com/exampleowner-stack-evil/publikclip.git", False),
    ("https://github.com/someone-else/publikclip.git", False),
    ("https://gitlab.com/exampleowner-stack/publikclip.git", False),
])
def test_the_default_prefixes_are_the_private_github_account(sh, pa, url, expected):
    gw, runner = pa
    git(gw.setup, gw.live, "remote", "set-url", "private", url)
    assert sh.push_allowed(gw.live, "private", git=runner) is expected


def test_an_unknown_remote_is_not_allowed(sh, pa):
    gw, runner = pa
    assert sh.push_allowed(gw.live, "nonexistent", git=runner, prefixes=[gw.url_prefix]) is False
