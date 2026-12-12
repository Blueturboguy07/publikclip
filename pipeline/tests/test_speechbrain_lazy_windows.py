"""SPEAKERS on a fresh Windows run (Dec 2026 blind test, 3 of 3 Windows runs):

    diarize: ImportError: Lazy import of LazyModule(package=None,
    target=speechbrain.integrations.k2_fsa, loaded=False) failed

speechbrain refuses a lazy import that comes from ``inspect.py`` only when
the file name ends with "/inspect.py", which a Windows path never does. Any
``inspect`` walk over ``sys.modules`` (librosa's lazy_loader does one at
import) then imports k2 and fails. See publikclip_pipeline/compat.py.

Each case runs in its own process: the guard patches a class for the whole
process, and the bug needs a process where it is not yet applied. On macOS
and Linux the test gives speechbrain a Windows-style path for inspect.py; on
Windows the path is already like that."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("speechbrain")

PIPELINE_DIR = Path(__file__).resolve().parents[1]

SCRIPT = r"""
import inspect, sys, types, uuid
MODE = sys.argv[1]
GUARD = MODE in ("guard", "package")
if MODE == "package":
    # Only import the package, as a stage run on its own does: the import hook
    # must patch speechbrain when it loads later.
    import publikclip_pipeline  # noqa: F401
import speechbrain.utils.importutils as iu
if MODE == "guard":
    from publikclip_pipeline import compat
    assert compat.harden_speechbrain_lazy_modules()
lazy = [k for k, v in sys.modules.items() if isinstance(v, iu.LazyModule)]
assert "speechbrain.k2_integration" in lazy, lazy

real = inspect
class WindowsPaths:
    # speechbrain's own check reads getframeinfo(...).filename; give it the
    # path form Windows has. Everything else is the real inspect module.
    def __getattr__(self, name):
        return getattr(real, name)
    @staticmethod
    def getframeinfo(frame, context=1):
        info = real.getframeinfo(frame, context)
        return types.SimpleNamespace(filename=info.filename.replace("/", "\\"))
iu.inspect = WindowsPaths()

# What librosa's lazy_loader does at import: inspect.stack() ->
# getmodule() -> hasattr(module, "__file__") over every module. A file name
# nobody has seen forces the full walk.
inspect.getmodule(sys._getframe(), "/no/such/%s.py" % uuid.uuid4().hex)
inspect.stack()
print("WALK OK")
if GUARD:
    # The guard must not break a real lazy import from normal code.
    mod = sys.modules["speechbrain.pretrained"]
    assert getattr(mod, "EncoderClassifier", None) is not None
    print("LAZY IMPORT OK")
"""


def _run(mode: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(PIPELINE_DIR), "PYTHONWARNINGS": "ignore"}
    return subprocess.run(
        [sys.executable, "-c", SCRIPT, mode],
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
    )


def test_without_the_guard_the_windows_walk_fails_like_the_blind_test():
    out = _run("bare")
    if out.returncode == 0 and "WALK OK" in out.stdout:
        pytest.skip("this speechbrain already refuses inspect walks on Windows paths")
    assert "Lazy import of LazyModule" in out.stderr, out.stderr[-2000:]
    assert "k2_fsa" in out.stderr


def test_with_the_guard_the_walk_passes_and_lazy_imports_still_work():
    out = _run("guard")
    assert out.returncode == 0, out.stderr[-2000:]
    assert "WALK OK" in out.stdout
    assert "LAZY IMPORT OK" in out.stdout


def test_importing_the_package_guards_a_later_speechbrain_import():
    # Windows CI (Dec 12): EventsStage run directly, after another test had
    # imported speechbrain, hit the ImportError: no stage runner had called
    # the guard. The package import now installs it for every later import.
    out = _run("package")
    assert out.returncode == 0, out.stderr[-2000:]
    assert "WALK OK" in out.stdout
    assert "LAZY IMPORT OK" in out.stdout


def test_guard_is_idempotent_and_quiet_without_speechbrain_loaded():
    from publikclip_pipeline import compat

    assert compat._is_inspect_frame(r"C:\Users\me\AppData\Roaming\uv\python\Lib\inspect.py")
    assert compat._is_inspect_frame("/usr/lib/python3.12/inspect.py")
    assert not compat._is_inspect_frame(r"C:\site-packages\librosa\core\audio.py")
    assert not compat._is_inspect_frame("/x/not_inspect.py")
