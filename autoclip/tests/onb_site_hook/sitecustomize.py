"""Auto-loaded via PYTHONPATH in onboarding tests to keep real Chromium safe and observable.

Active ONLY when ONB_HOOK_ACTIVE=1:
  - Records launch_persistent_context / launch calls (including raw_headless and user_data_dir).
  - Forces headless=True so CI / SSH never pops up a GUI window while still running real Chromium + disk profiles.
  - Aborts any non-loopback network request so tests can never contact real platforms.
  - If ONB_CLOSE_WINDOW_ON_LOAD=1, closes the page on its first load to simulate a user closing the sign-in window.
"""
from __future__ import annotations

import importlib
import json
import os
import time
from pathlib import Path
from urllib.parse import urlparse

if os.environ.get("ONB_HOOK_ACTIVE") == "1":
    _EVENTS_ENV = os.environ.get("ONB_HOOK_EVENTS")
    _CLOSE_ON_LOAD = os.environ.get("ONB_CLOSE_WINDOW_ON_LOAD") == "1"

    def _record(kind: str, **fields) -> None:
        if not _EVENTS_ENV:
            return
        p = Path(_EVENTS_ENV)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"kind": kind, "ts": time.time(), **fields}) + "\n")

    def _install_loopback_fence(ctx) -> None:
        def _route(route):
            u = urlparse(route.request.url)
            host = (u.hostname or "").lower()
            if host in ("127.0.0.1", "localhost", "::1") or u.scheme in ("data", "about", "blob"):
                route.continue_()
            else:
                _record("blocked_external_url", url=route.request.url)
                route.abort("internetdisconnected")

        ctx.route("**/*", _route)

        if _CLOSE_ON_LOAD:
            closed = {"done": False}

            def _watch_page(page):
                def _on_load(_p=None):
                    if closed["done"]:
                        return
                    url = getattr(page, "url", "") or ""
                    if url.startswith("http://127.0.0.1"):
                        closed["done"] = True
                        _record("person_closed_window", url=url)
                        try:
                            ctx.close()
                        except Exception:
                            try:
                                page.close()
                            except Exception:
                                pass

                page.on("load", _on_load)

            ctx.on("page", _watch_page)
            for p in list(getattr(ctx, "pages", []) or []):
                _watch_page(p)

    class _WrappedChromium:
        def __init__(self, real_chromium):
            self._real = real_chromium

        def launch_persistent_context(self, *args, **kw):
            user_data_dir = str(args[0] if args else kw.get("user_data_dir") or "")
            raw_headless = kw.get("headless")
            _record(
                "launch_persistent_context",
                raw_headless=raw_headless,
                user_data_dir=user_data_dir,
                channel=kw.get("channel"),
            )
            kw["headless"] = True
            ctx = self._real.launch_persistent_context(*args, **kw)
            _install_loopback_fence(ctx)
            _record("browser_appeared", user_data_dir=user_data_dir)
            return ctx

        def launch(self, *args, **kw):
            _record("launch", raw_headless=kw.get("headless"), channel=kw.get("channel"))
            kw["headless"] = True
            return self._real.launch(*args, **kw)

        def __getattr__(self, name):
            return getattr(self._real, name)

    class _WrappedPlaywright:
        def __init__(self, real_pw):
            self._real = real_pw
            self.chromium = _WrappedChromium(real_pw.chromium)

        def __getattr__(self, name):
            return getattr(self._real, name)

    class _WrappedSyncCM:
        def __init__(self, real_cm):
            self._cm = real_cm

        def __enter__(self):
            return _WrappedPlaywright(self._cm.__enter__())

        def __exit__(self, *exc):
            return self._cm.__exit__(*exc)

        def start(self):
            return _WrappedPlaywright(self._cm.start())

        def __getattr__(self, name):
            return getattr(self._cm, name)

    def _patch(mod_name: str) -> None:
        try:
            mod = importlib.import_module(mod_name)
        except Exception:
            return
        orig = getattr(mod, "sync_playwright", None)
        if orig is None or getattr(orig, "_onb_wrapped", False):
            return

        def _wrapped():
            return _WrappedSyncCM(orig())

        _wrapped._onb_wrapped = True
        mod.sync_playwright = _wrapped

    for _m in ("patchright.sync_api", "playwright.sync_api"):
        _patch(_m)
