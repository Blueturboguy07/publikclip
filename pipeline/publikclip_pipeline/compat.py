"""Fixes for third-party code that the pipeline cannot change at the source.

speechbrain's lazy modules on Windows (Dec 2026 blind test, 3 of 3 Windows
runs): every fresh run stopped at SPEAKERS with

    diarize: ImportError: Lazy import of LazyModule(package=None,
    target=speechbrain.integrations.k2_fsa, loaded=False) failed

How it happens:
  1. TRANSCRIBE calls ``whisperx.load_model``. That imports pyannote.audio,
     which imports speechbrain. speechbrain puts ``LazyModule`` objects into
     ``sys.modules`` (``speechbrain.k2_integration`` points at
     ``speechbrain.integrations.k2_fsa``, which needs the ``k2`` package that
     publikclip does not install).
  2. SPEAKERS imports librosa. librosa's ``lazy_loader`` calls
     ``inspect.stack()``, and ``inspect.getmodule`` walks ``sys.modules`` with
     ``hasattr(module, "__file__")``. That touches the lazy module.
  3. ``LazyModule.ensure_module`` is meant to refuse a touch that comes from
     ``inspect.py`` (it raises AttributeError, which ``hasattr`` swallows). It
     tests ``filename.endswith("/inspect.py")``. On Windows the path is
     ``C:\\...\\Lib\\inspect.py``, so the test fails, speechbrain imports k2,
     and the ImportError escapes ``hasattr``.
A resume passed because TRANSCRIBE was cached: whisperx, and so speechbrain,
was never imported in that process. macOS passed because its paths use "/".

The fix makes the same refusal with the file NAME of the calling frame, on
either path separator, before speechbrain's own check runs. It patches the
class, so the lazy modules that already exist are covered too."""

from __future__ import annotations

import functools
import importlib.abc
import os
import socket
import sys

from . import config

_PATCHED_FLAG = "_publikclip_inspect_guard"
_IMPORTUTILS = "speechbrain.utils.importutils"


@functools.cache
def limit_waits() -> None:
    """No library may wait for ever on a connection that went silent (rule WAIT-1). nltk, torch.hub
    and speechbrain open addresses with no timeout, Hugging Face asks for a model's file list with
    ``timeout=None``, and a call that names its own limit keeps it. Called before the steps of a run."""
    socket.setdefaulttimeout(config.HTTP_TIMEOUT)
    # Hugging Face's xet transfer waits for many minutes on a dead connection
    # and starts over after a stop. The plain download gives up after about a
    # minute and continues a partial file. Read when huggingface_hub loads.
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    _limit_requests()
    _limit_httpx()


def _limit_requests() -> None:
    try:
        from requests import ConnectionError as NoConnection, ReadTimeout
        from requests.adapters import HTTPAdapter
    except ImportError:  # only some of the dependencies are installed: nothing here uses it
        return
    send = HTTPAdapter.send

    def endless(timeout) -> bool:
        if isinstance(timeout, tuple):
            return None in timeout
        # A urllib3 Timeout: each half can be left open, and `total` limits both.
        if hasattr(timeout, "connect_timeout"):
            return timeout.total is None and None in (timeout._connect, timeout._read)
        return not timeout

    def send_with_limit(self, request, stream=False, timeout=None, *args, **kwargs):
        if not endless(timeout):
            return send(self, request, stream, timeout, *args, **kwargs)
        try:
            return send(self, request, stream, config.HTTP_TIMEOUT, *args, **kwargs)
        except ReadTimeout as err:
            # A caller with no limit does not expect this error. As a lost connection it is
            # handled: transformers and huggingface_hub then use the files that are here.
            raise NoConnection(*err.args, request=request) from err

    HTTPAdapter.send = send_with_limit


def _limit_httpx() -> None:
    try:
        from httpx import HTTPTransport
    except ImportError:
        return
    handle = HTTPTransport.handle_request

    def handle_with_limit(self, request):
        named = request.extensions.get("timeout") or {}
        if named.get("connect") is None or named.get("read") is None:
            limits = dict.fromkeys(("connect", "read", "write", "pool"), config.HTTP_TIMEOUT)
            request.extensions = {**request.extensions, "timeout": limits}
        return handle(self, request)

    HTTPTransport.handle_request = handle_with_limit


def _is_inspect_frame(filename: str) -> bool:
    return filename.replace("\\", "/").rsplit("/", 1)[-1] == "inspect.py"


class _GuardOnImport(importlib.abc.MetaPathFinder):
    """Patches LazyModule the moment speechbrain.utils.importutils is loaded,
    whoever imports it (pyannote inside whisperx, SER, a test). The Windows CI
    run showed the other entry points: a stage run on its own (no stage
    runner) imported librosa after speechbrain and hit the same ImportError."""

    def find_spec(self, fullname, path, target=None):
        if fullname != _IMPORTUTILS:
            return None
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is None or spec.loader is None or not hasattr(spec.loader, "exec_module"):
                continue
            original_exec = spec.loader.exec_module

            def exec_module(module, _original=original_exec):
                _original(module)
                lazy = getattr(module, "LazyModule", None)
                if lazy is not None:
                    _patch(lazy)

            spec.loader.exec_module = exec_module
            return spec
        return None


def install_import_guard() -> None:
    """Guard speechbrain's lazy modules from the first import on (called when
    the package loads). Also patches a speechbrain that is already loaded."""
    if not any(isinstance(f, _GuardOnImport) for f in sys.meta_path):
        sys.meta_path.insert(0, _GuardOnImport())
    harden_speechbrain_lazy_modules()


def harden_speechbrain_lazy_modules(import_if_missing: bool = False) -> bool:
    """Patch speechbrain's LazyModule so that an ``inspect`` walk over
    ``sys.modules`` never imports a lazy module, on any OS.

    Patches only when speechbrain is already imported, unless
    ``import_if_missing`` (the ASR stage asks for that before whisperx can
    import it). Safe to call many times. Returns True when the guard is in
    place."""
    if _IMPORTUTILS not in sys.modules:
        if not import_if_missing and "speechbrain" not in sys.modules:
            return False
        try:
            import speechbrain.utils.importutils  # noqa: F401
        except Exception:  # noqa: BLE001 - not installed: nothing to guard
            return False
    importutils = sys.modules.get(_IMPORTUTILS)
    lazy = getattr(importutils, "LazyModule", None)
    if lazy is None:
        return False
    _patch(lazy)
    return True


_INTROSPECTION_ATTRS = frozenset({
    "__file__",
    "__path__",
    "__spec__",
    "__wrapped__",
    "__pytest_wrapped__",
})


def _patch(lazy: type) -> None:
    if getattr(lazy, _PATCHED_FLAG, False):
        return
    original = lazy.ensure_module
    original_getattr = lazy.__getattr__

    def ensure_module(self, stacklevel: int):
        # Same frame speechbrain inspects: the caller of __getattr__.
        # DeprecatedModuleRedirect.ensure_module calls this one with
        # stacklevel + 1, so the count stays right for both classes.
        try:
            caller = sys._getframe(stacklevel + 1)
        except ValueError:
            caller = None
        if caller is not None and _is_inspect_frame(caller.f_code.co_filename):
            raise AttributeError(f"{self.__name__} is not loaded during an inspect walk")
        return original(self, stacklevel + 1)

    def __getattr__(self, attr: str):
        # Tools like hypothesis and inspect walk sys.modules with getattr(mod, "__file__", None).
        # Refuse unloaded metadata lookups so optional integrations (k2, flair) are not imported.
        if attr in _INTROSPECTION_ATTRS and getattr(self, "lazy_module", None) is None:
            raise AttributeError(attr)
        return original_getattr(self, attr)

    lazy.ensure_module = ensure_module
    lazy.__getattr__ = __getattr__
    setattr(lazy, _PATCHED_FLAG, True)
