"""Shared plumbing for tests that drive the REAL patchright and Chrome (headless) against a fake site.

conftest.py replaces patchright and playwright in sys.modules with a recording tripwire. A test module that needs
the real library must import it without leaving the tripwire damaged for every other file. Two modules doing
this on their own broke each other (the second import found `patchright` re-executed without its `_impl`
submodule attribute), so the loading lives here, once per process:

  real_patchright()          idempotent; loads the real package on first use and puts the conftest mocks back
  patched_browser(mp, site)  context manager: during the block `patchright` and `patchright.sync_api` are the real
                             ones with `sync_playwright` redirected to launch headless and call `site.install(ctx)`
                             on every new persistent context; on exit the conftest mocks are back (monkeypatch)
"""
from __future__ import annotations

import contextlib
import importlib
import sys

NAMES = ("patchright", "patchright.sync_api", "patchright.async_api", "playwright", "playwright.sync_api", "playwright.async_api")

_REAL: dict = {}


def real_patchright() -> dict:
    """{"pkg": real patchright package, "sync_api": real patchright.sync_api}, loaded once per process."""
    if _REAL:
        return _REAL
    saved = {n: sys.modules.pop(n) for n in NAMES if n in sys.modules}
    try:
        sync_api = importlib.import_module("patchright.sync_api")
        _REAL["pkg"], _REAL["sync_api"] = sys.modules["patchright"], sync_api
    finally:
        for n in NAMES:
            sys.modules.pop(n, None)
        sys.modules.update(saved)
    return _REAL


class _Chromium:
    def __init__(self, real, site):
        self._real, self._site = real, site

    def launch_persistent_context(self, **kw):
        kw["headless"] = True  # tests never raise a window
        if hasattr(self._site, "launch_kwargs"):
            self._site.launch_kwargs.append(dict(kw))
        ctx = self._real.launch_persistent_context(**kw)
        self._site.install(ctx)
        return ctx

    def __getattr__(self, name):
        return getattr(self._real, name)


class _Playwright:
    def __init__(self, real, site):
        self.chromium = _Chromium(real.chromium, site)
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)


class _SyncPlaywright:
    def __init__(self, cm, site):
        self._cm, self._site = cm, site

    def __enter__(self):
        return _Playwright(self._cm.__enter__(), self._site)

    def __exit__(self, *exc):
        return self._cm.__exit__(*exc)


@contextlib.contextmanager
def patched_browser(monkeypatch, site):
    """Real patchright with a headless launch that installs `site`; the conftest mocks return on exit."""
    real = real_patchright()
    shim = type(sys)("patchright.sync_api")
    shim.__dict__.update({k: v for k, v in vars(real["sync_api"]).items() if not k.startswith("__")})
    shim.sync_playwright = lambda: _SyncPlaywright(real["sync_api"].sync_playwright(), site)
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "patchright", real["pkg"])
        m.setitem(sys.modules, "patchright.sync_api", shim)
        yield real
