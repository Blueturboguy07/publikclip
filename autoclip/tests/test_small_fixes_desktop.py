"""AQ1a Windows process ancestry and review gestures."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
import venv

from hypothesis import given, seed, settings, strategies as st
import pytest

from autoclip import approvals

_REAL_POPEN = subprocess.Popen
_GESTURE = "AUTOCLIP_REVIEW_GESTURE"


@seed(421)
@settings(max_examples=24, database=None)
@given(
    pids=st.lists(st.integers(1, 2**20), min_size=6, max_size=6, unique=True),
    shell=st.sampled_from(("PublikClip-APP.EXE", "PUBLIKCLIP.EXE", "cmd.exe", "PowerShell.exe")),
    shim=st.sampled_from(("PYTHON.EXE", "PyThOnW.ExE")),
)
def test_AQ1a_property_windows_process_tables(pids, shell, shim):
    bot, first, second, third, missing, noise = pids
    expected_shell = shell.lower().removesuffix(".exe")
    starter = shim.lower().removesuffix(".exe")
    unrelated_app = {noise: (0, "publikclip-app.exe")}
    cases = [
        ({bot: (first, "python.exe"), first: (0, shell)}, expected_shell, expected_shell),
        ({bot: (first, "python.exe"), first: (second, shim), second: (0, shell)}, starter, expected_shell),
        ({bot: (first, "python.exe"), first: (second, shim), second: (third, shim),
          third: (0, shell)}, starter, starter),
        ({bot: (missing, "python.exe")}, "", ""),
        ({bot: (first, "python.exe"), first: (missing, shim)}, starter, ""),
        ({bot: (first, "python.exe"), first: (first, shim)}, starter, starter),
        ({bot: (first, shim), first: (bot, shim)}, starter, starter),
        ({first: (0, shell)}, "", ""),
    ]
    app_names = {"publikclip-app", "publikclip"}
    for table, ordinary, virtual in cases:
        table |= unrelated_app
        assert approvals._started_by(bot, table, False) == ordinary
        assert approvals._started_by(bot, table, True) == virtual
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(approvals, "_windows_parents", lambda: table)
            for in_venv, expected in ((False, ordinary), (True, virtual)):
                env = {_GESTURE: "publikclip-review-v1"}
                if not in_venv:
                    env["VIRTUAL_ENV"] = "stale-environment"
                process = SimpleNamespace(name="nt", getpid=lambda: bot, environ=env)
                runtime = SimpleNamespace(prefix="venv" if in_venv else "base", base_prefix="base")
                patch.setattr(approvals, "os", process)
                patch.setattr(approvals, "sys", runtime)
                assert approvals.desktop_mark() is (expected in app_names)


def test_AQ1a_python_shim_is_only_skipped_in_a_venv():
    table = {100: (101, "python.exe"), 101: (102, "PYTHONW.EXE"), 102: (0, "PUBLIKCLIP-APP.EXE")}
    assert approvals._started_by(100, table, True) == "publikclip-app"
    assert approvals._started_by(100, table, False) == "pythonw"


def test_AQ1a_missing_gesture_is_refused(monkeypatch):
    if os.name == "nt":
        pid = os.getpid()
        monkeypatch.setattr(approvals, "_windows_parents", lambda: {
            pid: (pid + 1, "python.exe"), pid + 1: (0, "publikclip-app.exe"),
        })
    else:
        monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: "/opt/publikclip-app\n")
    monkeypatch.setenv(_GESTURE, "publikclip-review-v1")
    assert approvals.desktop_mark() is True
    monkeypatch.delenv(_GESTURE, raising=False)
    assert approvals.desktop_mark() is False


def _run_local(args, env):
    # Use the real launch entry point for these named, local processes only.
    with _REAL_POPEN(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        assert proc.returncode == 0, stderr
        return json.loads(stdout)


@pytest.mark.skipif(os.name != "nt", reason="Windows process lineage requires real Windows processes")
def test_AQ1a_windows_desktop_and_cmd_processes(tmp_path):
    venv_root = tmp_path / "venv"
    venv.EnvBuilder(with_pip=False, system_site_packages=True).create(venv_root)
    venv_python = venv_root / "Scripts" / "python.exe"

    base_python = Path(sys._base_executable).resolve()
    launcher = tmp_path / "publikclip-app.exe"
    shutil.copyfile(base_python, launcher)
    for pattern in ("python*.dll", "vcruntime*.dll"):
        for dll in base_python.parent.glob(pattern):
            shutil.copyfile(dll, launcher.parent / dll.name)

    probe = tmp_path / "probe.py"
    probe.write_text(
        "import json, sys\n"
        "from autoclip.approvals import desktop_mark\n"
        "print(json.dumps([sys.prefix != sys.base_prefix, desktop_mark()]))\n",
        encoding="utf-8",
    )
    launch_script = tmp_path / "launch.py"
    launch_script.write_text(
        "import os, subprocess, sys\n"
        "env = {k: v for k, v in os.environ.items() if k != 'PYTHONHOME'}\n"
        "raise SystemExit(subprocess.call(sys.argv[1:], env=env))\n",
        encoding="utf-8",
    )

    # Include the running test interpreter's dependencies, including when it is itself a venv.
    paths = [str(Path(p).resolve()) for p in sys.path if p and Path(p).exists()]
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(paths))
    for name in ("PYTHONHOME", "VIRTUAL_ENV", _GESTURE):
        env.pop(name, None)
    app = [str(launcher), str(launch_script), str(venv_python), str(probe)]
    app_env = dict(env, PYTHONHOME=sys.base_prefix)
    assert _run_local(app, dict(app_env, **{_GESTURE: "publikclip-review-v1"})) == [True, True]
    assert _run_local(app, app_env) == [True, False]

    cmd = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
    command = f'"{venv_python}" "{probe}"'
    cmd_line = f'"{cmd}" /d /s /c "{command}"'
    assert _run_local(cmd_line, dict(env, **{_GESTURE: "publikclip-review-v1"})) == [True, False]
