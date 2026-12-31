"""Compatibility shims for third-party import-time traps.

speechbrain >= 1.0 registers LazyModule objects in sys.modules at `import
speechbrain` (e.g. speechbrain.k2_integration -> speechbrain.integrations.k2_fsa).
Their __getattr__ performs the real import on first attribute access. When the
target needs an optional dependency that is not installed (k2), the access
raises ImportError instead of AttributeError. Library code that probes every
module in sys.modules (inspect, torch, lightning, transformers loading paths)
then dies with "Lazy import of LazyModule(...) failed" in the middle of an
unrelated model load.

neutralize_broken_lazy_modules() swaps those unusable lazy modules for stubs
that answer attribute probes with AttributeError, leaving usable ones alone.
"""

from __future__ import annotations

import importlib.util
import sys
import types

# Targets that import fine as modules but fail at load time without an
# optional third-party package, so find_spec on the target alone is not enough.
# Keyed by target module prefix; every listed package must be importable.
_TARGET_REQUIRES = {
    "speechbrain.integrations.k2_fsa": ("k2",),
    "speechbrain.integrations.nlp": ("flair", "spacy"),
    "speechbrain.integrations.numba": ("numba",),
}


def _make_stub(name: str) -> types.ModuleType:
    stub = types.ModuleType(name)

    def __getattr__(attr: str):  # noqa: N807 - module-level hook
        raise AttributeError(f"module {name!r} has no attribute {attr!r} (optional dependency missing)")

    stub.__getattr__ = __getattr__  # type: ignore[attr-defined]
    return stub


def _has_spec(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, AttributeError):
        return False
    except Exception:  # noqa: BLE001 - any odd finder failure means "not importable"
        return False


def _target_importable(target: str, package: str | None) -> bool:
    if package:
        target = f"{package}.{target}" if not target.startswith(".") else f"{package}{target}"
    if not _has_spec(target):
        return False
    for prefix, deps in _TARGET_REQUIRES.items():
        if target == prefix or target.startswith(prefix + "."):
            if not all(_has_spec(dep) for dep in deps):
                return False
    return True


def neutralize_broken_lazy_modules() -> list[str]:
    """Replace speechbrain LazyModules whose target cannot be imported with
    AttributeError-raising stubs. Returns the replaced module names. Idempotent
    and never raises."""
    try:
        before = set(sys.modules)
        try:
            from speechbrain.utils.importutils import LazyModule
        except Exception:  # noqa: BLE001 - not installed (or broken): nothing to do
            # Python forgets the package that failed but keeps the parts it had loaded, and
            # those parts break every later import. Forget them too, so the next try is a clean one.
            for name in set(sys.modules) - before:
                if name.partition(".")[0] == "speechbrain":
                    sys.modules.pop(name, None)
            return []

        replaced: list[str] = []
        for name, mod in list(sys.modules.items()):
            try:
                # type() avoids triggering the lazy __getattr__ on the probe itself.
                if not isinstance(mod, LazyModule):
                    continue
                target = object.__getattribute__(mod, "target")
                package = object.__getattribute__(mod, "package")
                if object.__getattribute__(mod, "lazy_module") is not None:
                    continue  # already imported successfully
                if _target_importable(target, package):
                    continue
                sys.modules[name] = _make_stub(name)
                parent_name, _, child = name.rpartition(".")
                parent = sys.modules.get(parent_name) if parent_name else None
                if parent is not None and child:
                    try:
                        if child in vars(parent) and vars(parent)[child] is mod:
                            setattr(parent, child, sys.modules[name])
                    except Exception:  # noqa: BLE001
                        pass
                replaced.append(name)
            except Exception:  # noqa: BLE001
                continue
        return replaced
    except Exception:  # noqa: BLE001
        return []
