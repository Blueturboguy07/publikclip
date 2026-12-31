"""Marketplace connection probes, SPA hydration polling, and CLI check coverage."""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from autoclip import connections


class _FakeLocator:
    def __init__(self, count: int) -> None:
        self._count = count

    def count(self) -> int:
        return self._count


class _HydratingPage:
    """Simulates a Next.js SPA shell that mounts authenticated or login DOM after N ticks."""

    def __init__(self, url: str, *, match_selectors: set[str], mount_after_waits: int = 2) -> None:
        self.url = url
        self._match = match_selectors
        self._mount_after = mount_after_waits
        self.waits = 0

    def goto(self, url: str, **_kwargs) -> None:
        self.url = url

    def wait_for_timeout(self, _ms: int) -> None:
        self.waits += 1

    def locator(self, selector: str) -> _FakeLocator:
        if self.waits < self._mount_after:
            return _FakeLocator(0)
        return _FakeLocator(1 if selector in self._match else 0)


@pytest.fixture
def env(make_env):
    return make_env()


def test_home_urls_point_to_live_spa_entrypoints():
    assert connections.HOME_URLS["contentrewards"] == "https://contentrewards.com/"
    assert connections.HOME_URLS["vyro"] == "https://app.vyro.com/"
    assert connections.HOME_URLS["clipster"] == "https://www.clipster.com/discover"


@pytest.mark.parametrize(
    ("marketplace", "selector"),
    [
        ("vyro", 'a[href="/campaigns/add-clips"]'),
        ("vyro", 'a[href="/earnings"]'),
        ("clipster", "button#profile-menu-button"),
        ("clipster", 'a[href="/activity/campaigns"]'),
    ],
)
def test_check_waits_for_spa_hydration_before_marking_connected(env, marketplace, selector):
    page = _HydratingPage(
        connections.HOME_URLS[marketplace],
        match_selectors={selector},
        mount_after_waits=3,
    )

    @contextmanager
    def opener(_pdir, **_kw):
        yield (None, page)

    row = connections.check(env.conn, env.cfg, marketplace, opener=opener)
    assert row.status == "connected"
    assert row.detail == "ok"
    assert page.waits >= 3


@pytest.mark.parametrize(
    ("marketplace", "selector", "waits"),
    [
        ("contentrewards", 'a[href^="/login"]', 0),
        ("vyro", 'a[href="/login"]', 2),
        ("clipster", "button#header-sign-in-button", 2),
        ("clipster", 'a[href*="client.clipster.com/login"]', 2),
    ],
)
def test_check_detects_login_selectors_after_spa_hydration(env, marketplace, selector, waits):
    page = _HydratingPage(
        connections.HOME_URLS[marketplace],
        match_selectors={selector},
        mount_after_waits=waits,
    )

    @contextmanager
    def opener(_pdir, **_kw):
        yield (None, page)

    row = connections.check(env.conn, env.cfg, marketplace, opener=opener)
    assert row.status == "needs_login"
    assert row.detail == "login_page"
