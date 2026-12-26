"""A movable clock for tests that need autoclip to believe it is a specific moment.

There is no clock seam in the contract, so the clock is replaced at the standard library boundary:
every `datetime` class (and every `datetime` module alias) bound inside an `autoclip*` module is
swapped for a subclass whose now() and utcnow() read this clock. Real datetime instances still pass
isinstance checks against the fake class. Nothing else is touched: time.sleep, time.time and
time.monotonic keep whatever the test (or the marketplace_page fixture) set.

    clock = FakeClock(at(12, 9)).install(monkeypatch)
    clock.advance(timedelta(minutes=1))
"""
from __future__ import annotations

import datetime as _dt
import sys
import types
from datetime import datetime as _RealDatetime
from datetime import timedelta, timezone


_ACTIVE: dict = {}  # {"clock": FakeClock} while a clock is installed in the running test


def active_clock():
    """The installed FakeClock of the running test, or None."""
    return _ACTIVE.get("clock")


class FakeClock:
    def __init__(self, start: _RealDatetime) -> None:
        assert start.tzinfo is not None, "FakeClock needs an aware UTC start"
        self._now = start

    def now(self) -> _RealDatetime:
        return self._now

    def set(self, when: _RealDatetime) -> None:
        self._now = when

    def advance(self, delta: timedelta) -> None:
        self._now = self._now + delta

    def install(self, monkeypatch) -> "FakeClock":
        # A clock is already installed in this test (for example the fixed midday start the loop
        # suites get from conftest): the autoclip modules are already bound to the fake class, so
        # only repoint it. Installing a second class would leave them reading the first clock.
        if _ACTIVE:
            monkeypatch.setitem(_ACTIVE, "clock", self)
            return self
        clock_ref = _ACTIVE
        monkeypatch.setitem(_ACTIVE, "clock", self)
        # Import every autoclip module NOW, while `datetime` is still the real one, so none of them
        # can bind the fake class for good by importing lazily during a test (that would leak the
        # clock into later tests). monkeypatch restores the bindings made below.
        import importlib
        import pkgutil

        import autoclip

        for info in pkgutil.walk_packages(autoclip.__path__, "autoclip."):
            try:
                importlib.import_module(info.name)
            except Exception:  # a module that cannot import here fails loudly in its own tests
                pass

        class _Meta(type):
            def __instancecheck__(cls, inst):
                return isinstance(inst, _RealDatetime)

            def __subclasscheck__(cls, sub):
                return issubclass(sub, _RealDatetime)

        class FakeDatetime(_RealDatetime, metaclass=_Meta):
            @classmethod
            def now(cls, tz=None):
                cur = clock_ref["clock"]._now
                return cur.astimezone(tz) if tz is not None else cur.astimezone(timezone.utc).replace(tzinfo=None)

            @classmethod
            def utcnow(cls):
                return clock_ref["clock"]._now.astimezone(timezone.utc).replace(tzinfo=None)

            @classmethod
            def today(cls):
                return cls.now()

        proxy = types.ModuleType("datetime")
        proxy.__dict__.update({k: v for k, v in vars(_dt).items() if not k.startswith("__")})
        proxy.datetime = FakeDatetime
        for name, mod in list(sys.modules.items()):
            if not name.startswith("autoclip") or mod is None:
                continue
            for attr, val in list(vars(mod).items()):
                if val is _RealDatetime:
                    monkeypatch.setattr(mod, attr, FakeDatetime, raising=False)
                elif val is _dt:
                    monkeypatch.setattr(mod, attr, proxy, raising=False)
        # Lazy imports inside functions (`from datetime import datetime`) read the stdlib module.
        monkeypatch.setattr(_dt, "datetime", FakeDatetime)
        return self
