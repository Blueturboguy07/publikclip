"""Exercise the macOS browser launcher contract without starting a real browser."""
from __future__ import annotations

import ctypes
import json
import os
import select
import shlex
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from hypothesis import HealthCheck, example, given, settings, strategies as st

from autoclip.post import chrome_own


macos = pytest.mark.skipif(sys.platform != "darwin", reason="requires a macOS launcher")
# Capture Popen before the suite guard activates. Only the local probes below use it.
_probe_popen = subprocess.Popen
_python = sys.executable
_source_root = Path(chrome_own.__file__).resolve().parents[2]
_timeout = 5

_BROWSER_C = r"""
#include <fcntl.h>
#include <mach-o/dyld.h>
#include <stdint.h>
#include <sys/stat.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

extern char **environ;

int main(int argc, char **argv) {
    if (getenv("CO_WAIT")) {
        char path[4096];
        uint32_t size = sizeof(path);
        struct stat executable;
        if (_NSGetExecutablePath(path, &size) != 0 || stat(path, &executable) != 0) {
            perror("cannot identify running browser");
            return 3;
        }
        printf("%d %llu %llu\n", getpid(), (unsigned long long)executable.st_dev,
               (unsigned long long)executable.st_ino);
        fflush(stdout);
        return getchar() == EOF ? 1 : 0;
    }

    printf("%d\n%d\n", getpid(), argc - 1);
    for (int i = 1; i < argc; i++) {
        fwrite(argv[i], 1, strlen(argv[i]) + 1, stdout);
    }
    int input_open = fcntl(3, F_GETFD) != -1;
    int output_open = fcntl(4, F_GETFD) != -1;
    printf("%d%d", input_open, output_open);
    putchar(0);
    if (getenv("CO_PIPES") && input_open && output_open) {
        char token;
        if (read(3, &token, 1) != 1 || write(4, &token, 1) != 1) {
            return 2;
        }
    }
    for (char **entry = environ; *entry; entry++) {
        fwrite(*entry, 1, strlen(*entry) + 1, stdout);
    }
    return 0;
}
"""

_PIPE_EXEC = """
import fcntl
import os
import sys

# Duplicate both sources above the destination slots before assigning 3 and 4.
read_fd, write_fd = [fcntl.fcntl(int(fd), fcntl.F_DUPFD_CLOEXEC, 5) for fd in sys.argv[1:3]]
for fd in sys.argv[1:3]:
    os.close(int(fd))
os.dup2(read_fd, 3)
os.dup2(write_fd, 4)
os.execv(sys.argv[3], sys.argv[3:])
"""


@contextmanager
def probe_process(args, **kwargs):
    with _probe_popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=_timeout)


def probe_output(args, **kwargs):
    with probe_process(args, **kwargs) as proc:
        output, errors = proc.communicate(timeout=_timeout)
        assert proc.returncode == 0, errors.decode(errors="replace")
        return output, proc.pid


@pytest.fixture(scope="module")
def probe_binary(tmp_path_factory):
    directory = tmp_path_factory.mktemp("CO fake browser's bin")
    source = directory / "probe.c"
    source.write_text(_BROWSER_C)
    binary = directory / "fake browser"
    probe_output(["/usr/bin/clang", str(source), "-o", str(binary)])
    return binary


def launcher_for(binary, home):
    path = Path(chrome_own.browser_path(str(binary), home))
    assert path.parent == home / "launchers"
    assert path.is_file()
    return path


def read_browser_record(output):
    pid, count, record = output.split(b"\n", 2)
    assert record.endswith(b"\0")
    fields = record[:-1].decode().split("\0")
    count = int(count)
    env = dict(field.split("=", 1) for field in fields[count + 1 :])
    return int(pid), fields[:count], fields[count], env


def probe_environment(directory):
    return {
        "PATH": "/usr/bin:/bin",
        "PWD": str(directory),
        "CO_VALUE": "spaces, 'quotes', \"double quotes\", $ and 記号\nnext line",
        "CO_EMPTY": "",
        "LC_ALL": "C",
    }


def browser_with_pipes(path, args, directory):
    with ExitStack() as stack:
        pipe_read, pipe_feed = os.pipe()
        pipe_result, pipe_write = os.pipe()
        for fd in (pipe_read, pipe_feed, pipe_result, pipe_write):
            stack.callback(os.close, fd)
        os.write(pipe_feed, b"Q")
        env = {**probe_environment(directory), "CO_PIPES": "1"}
        output, pid = probe_output(
            [_python, "-I", "-S", "-c", _PIPE_EXEC, str(pipe_read), str(pipe_write), str(path), *args],
            cwd=directory,
            env=env,
            pass_fds=(pipe_read, pipe_write),
        )
        actual_pid, actual_args, fds, _ = read_browser_record(output)
        assert actual_pid == pid, "the browser must replace the launcher process"
        assert actual_args == args
        assert fds == "11", "both Playwright pipe descriptors must still be open"
        ready, _, _ = select.select([pipe_result], [], [], 0)
        assert ready and os.read(pipe_result, 1) == b"Q", "fds 3 and 4 must carry the same pipes"


def browser_identity_at_start(path):
    libsystem = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    responsible = libsystem.responsibility_get_pid_responsible_for_pid
    responsible.argtypes = (ctypes.c_int,)
    responsible.restype = ctypes.c_int

    with probe_process([str(path)], env={"CO_WAIT": "1"}, stdin=subprocess.PIPE) as proc:
        ready, _, _ = select.select([proc.stdout], [], [], _timeout)
        assert ready, "browser did not report its identity"
        report = proc.stdout.readline()
        assert report, f"{path} exited before reporting its identity"
        pid, device, inode = map(int, report.split())
        assert pid == proc.pid
        answer = responsible(pid)
        _, errors = proc.communicate(b"\n", timeout=_timeout)
        assert proc.returncode == 0, errors.decode(errors="replace")
        return pid, answer, (device, inode)


def assert_own_browser(launcher, browser):
    pid, answer, identity = browser_identity_at_start(launcher)
    executable = browser.stat()
    assert identity == (executable.st_dev, executable.st_ino), f"{launcher} ran the wrong browser for {browser}"
    assert answer == pid, f"{launcher} did not make {browser} its own responsible process"


@macos
def test_CO1_launched_browser_is_its_own_responsible_process(probe_binary, tmp_path):
    direct_pid, direct_answer, _ = browser_identity_at_start(probe_binary)
    if direct_pid == direct_answer:
        pytest.skip("the direct launch is already its own responsible process on this host")
    assert direct_answer > 0, "libSystem did not identify the direct launch's responsible process"

    assert_own_browser(launcher_for(probe_binary, tmp_path), probe_binary)


@macos
@settings(max_examples=25, derandomize=True, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(args=st.lists(st.text(st.characters(blacklist_categories=("Cs",),
                                          blacklist_characters="\0"), max_size=30), max_size=40))
@example(args=[])
@example(args=["", "two words", "'single'", '"double"', "$(printf changed)", "one\ntwo", "日本語 🌱"] * 5
              + ["last", "", "\t", "$HOME", "--new-window"])
def test_CO2_preserves_argv_pid_and_playwright_pipes(probe_binary, tmp_path, args):
    browser_with_pipes(launcher_for(probe_binary, tmp_path), args, tmp_path)


@macos
def test_CO2_preserves_environment(probe_binary, tmp_path):
    env = probe_environment(tmp_path)
    direct, _ = probe_output([str(probe_binary)], cwd=tmp_path, env=env)
    launched, _ = probe_output([str(launcher_for(probe_binary, tmp_path))], cwd=tmp_path, env=env)
    shell_and_macos = {"SHLVL", "_", "__CF_USER_TEXT_ENCODING"}
    for output in (direct, launched):
        actual = read_browser_record(output)[3]
        assert {name: value for name, value in actual.items() if name not in shell_and_macos} == env


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_CO3_non_macos_returns_browser_without_creating_files(tmp_path, monkeypatch, platform):
    home = tmp_path / "absent"
    binary = str(tmp_path / "browser")
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", platform)
        result = chrome_own.browser_path(binary, home)
    assert result == binary
    assert not home.exists()


@macos
def test_CO3_unwritable_home_returns_browser(probe_binary, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(0o500)
    if os.access(home, os.W_OK):
        # A privileged runner can ignore permission bits but cannot make a file into a directory.
        home.chmod(0o700)
        (home / "launchers").touch()
    try:
        assert chrome_own.browser_path(str(probe_binary), home) == str(probe_binary)
        assert not (home / "launchers").is_dir()
    finally:
        home.chmod(0o700)


@macos
def test_CO3_runs_browser_when_launcher_python_is_gone(probe_binary, tmp_path, monkeypatch):
    python = tmp_path / "temporary python"
    python.symlink_to(_python)
    with monkeypatch.context() as patch:
        patch.setattr(sys, "executable", str(python))
        launcher = launcher_for(probe_binary, tmp_path)
    python.unlink()
    output, pid = probe_output([str(launcher), "", "still here"])
    assert read_browser_record(output)[:2] == (pid, ["", "still here"])


@macos
def test_CO3_runs_browser_when_launcher_script_is_gone(probe_binary, tmp_path):
    script = tmp_path / "temporary launcher script.py"
    shutil.copyfile(chrome_own.__file__, script)
    output, _ = probe_output([
        _python, "-c",
        "import runpy, sys; mod = runpy.run_path(sys.argv[1]); "
        "print(mod['browser_path'](sys.argv[2], sys.argv[3]))",
        str(script), str(probe_binary), str(tmp_path),
    ])
    launcher = Path(output.decode().strip())
    assert launcher.parent == tmp_path / "launchers"
    script.unlink()
    output, pid = probe_output([str(launcher), "", "still here"])
    assert read_browser_record(output)[:2] == (pid, ["", "still here"])


@macos
def test_CO4_launcher_location_permissions_and_no_environment_secret(probe_binary, tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOCLIP_HOME", str(tmp_path))
    secret = "co4-test-only-secret-8axnv5"
    monkeypatch.setenv("AUTOCLIP_CO4_SECRET", secret)
    launcher = Path(chrome_own.browser_path(str(probe_binary)))
    assert launcher.parent == tmp_path / "launchers"
    assert launcher.is_file()
    assert launcher.stat().st_mode & stat.S_IXUSR
    assert not launcher.stat().st_mode & (stat.S_IXGRP | stat.S_IXOTH)
    assert secret.encode() not in launcher.read_bytes()


@macos
def test_CO4_same_inputs_do_not_rewrite_launcher(probe_binary, tmp_path):
    launcher = launcher_for(probe_binary, tmp_path)
    baseline = launcher.read_bytes()
    os.utime(launcher, ns=(1_000_000_000, 1_000_000_000))
    mtime = launcher.stat().st_mtime_ns
    assert launcher_for(probe_binary, tmp_path) == launcher
    assert launcher.stat().st_mtime_ns == mtime
    assert launcher.read_bytes() == baseline


@macos
def test_CO4_distinct_browsers_have_distinct_launchers_in_quoted_home(probe_binary, tmp_path):
    home = tmp_path / "bot's home"
    second_binary = tmp_path / "another browser's bin"
    shutil.copy2(probe_binary, second_binary)
    first = launcher_for(probe_binary, home)
    first_contents = first.read_bytes()
    second = launcher_for(second_binary, home)
    assert first != second
    assert first.read_bytes() == first_contents
    for launcher in (first, second):
        output, pid = probe_output([str(launcher), "two words"])
        assert read_browser_record(output)[:2] == (pid, ["two words"])


@macos
def test_CO4_two_processes_can_create_the_same_launcher(probe_binary, tmp_path):
    cmd = [
        _python, "-c",
        "import json, sys; from autoclip.post.chrome_own import browser_path; "
        "print('ready', flush=True); sys.stdin.buffer.read(1); "
        "print(json.dumps(browser_path(sys.argv[1], sys.argv[2])))",
        str(probe_binary), str(tmp_path),
    ]
    with ExitStack() as stack:
        children = [
            stack.enter_context(probe_process(
                cmd, stdin=subprocess.PIPE, env={**os.environ, "PYTHONPATH": str(_source_root)},
            ))
            for _ in range(2)
        ]
        for child in children:
            ready, _, _ = select.select([child.stdout], [], [], _timeout)
            assert ready and child.stdout.readline() == b"ready\n"
        for child in children:
            child.stdin.write(b"!")
            child.stdin.flush()
        paths = []
        for child in children:
            output, errors = child.communicate(timeout=_timeout)
            assert child.returncode == 0, errors.decode(errors="replace")
            paths.append(Path(json.loads(output)))

    assert paths[0] == paths[1]
    assert paths[0].parent == tmp_path / "launchers"
    output, pid = probe_output([str(paths[0]), "race"])
    assert read_browser_record(output)[:2] == (pid, ["race"])


@pytest.fixture
def launch_recorder(monkeypatch):
    driver = MagicMock()
    for package in ("patchright.sync_api", "playwright.sync_api"):
        monkeypatch.setattr(sys.modules[package], "sync_playwright", lambda: nullcontext(driver))
    return driver


@macos
@pytest.mark.parametrize("entry", ["posting", "connect", "public-page"])
def test_CO1_profile_and_public_page_start_the_launcher(entry, probe_binary, tmp_path, monkeypatch, launch_recorder):
    from autoclip import connect_browser
    from autoclip.post import browser

    monkeypatch.setenv("AUTOCLIP_HOME", str(tmp_path))
    monkeypatch.setenv("AUTOCLIP_BROWSER_BIN", str(probe_binary))
    expected = launcher_for(probe_binary, tmp_path)
    profile = tmp_path / "profile"
    driver = launch_recorder

    if entry == "posting":
        session = browser.open_profile(profile, headless=True)
    elif entry == "connect":
        session = connect_browser.open_profile(SimpleNamespace(home=tmp_path), profile, "http://localhost")
    else:
        session = connect_browser.public_page(driver)
    with session:
        pass

    launch = driver.chromium.launch if entry == "public-page" else driver.chromium.launch_persistent_context
    assert launch.call_count == 1
    assert launch.call_args.kwargs.get("executable_path") == str(expected)


@macos
@pytest.mark.parametrize("reader", ["clipster-render", "clipster-catalog", "content-rewards"])
@pytest.mark.parametrize("fallback", [False, True], ids=["chrome", "chromium-fallback"])
def test_CO1_marketplace_reader_starts_the_launcher(
    reader, fallback, probe_binary, tmp_path, monkeypatch, launch_recorder,
):
    from autoclip import db
    from autoclip.config import Config
    from autoclip.post import browser
    from autoclip.scout import clipster
    from autoclip.submit import sync_cr

    monkeypatch.setenv("AUTOCLIP_HOME", str(tmp_path))
    monkeypatch.setattr(browser, "find_chrome_executable", lambda: probe_binary)
    cache = tmp_path / "browser-cache"
    chromium = cache / "chromium-999/chrome-mac/Chromium.app/Contents/MacOS/Chromium"
    chromium.parent.mkdir(parents=True)
    shutil.copy2(probe_binary, chromium)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(cache))
    expected_chrome = launcher_for(probe_binary, tmp_path)
    expected = launcher_for(chromium, tmp_path) if fallback else expected_chrome

    driver = launch_recorder
    launch = driver.chromium.launch_persistent_context if reader == "content-rewards" else driver.chromium.launch
    if fallback:
        launch.side_effect = [OSError("Chrome failed to start"), launch.return_value]

    if reader == "clipster-render":
        clipster.browser_render("http://localhost/discover")
    elif reader == "clipster-catalog":
        clipster.browser_catalog()
    else:
        profile = tmp_path / "marketplace-profile"
        profile.mkdir()
        cfg = Config(home=tmp_path, settings={"marketplace_profile_dir": str(profile)})
        driver.chromium.launch_persistent_context.return_value.new_page.return_value.url = "http://localhost/login"
        conn = db.connect(cfg)
        try:
            sync_cr.sync_contentrewards(conn, cfg, force=True)
        finally:
            conn.close()

    assert launch.call_count == (2 if fallback else 1)
    assert launch.call_args_list[0].kwargs.get("executable_path") == str(expected_chrome)
    assert launch.call_args.kwargs.get("executable_path") == str(expected)


_browser_name = st.text(alphabet="abZ09 '$\"\n雪-_.", min_size=1, max_size=14).map(lambda s: "probe-" + s)


@macos
@settings(max_examples=5, derandomize=True, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(names=st.tuples(_browser_name, _browser_name, _browser_name),
       directories=st.tuples(_browser_name, _browser_name, _browser_name),
       order=st.permutations((0, 1, 2)))
@example(names=("Chrome", "Chrome", "Chromium"),
         directories=("Google Chrome.app", "Chrome Beta.app", "Chromium.app"), order=(2, 0, 1))
def test_CO2_CO4_one_home_keeps_each_browser_launcher(probe_binary, tmp_path, names, directories, order):
    with TemporaryDirectory(dir=tmp_path) as case:
        root = Path(case)
        home = root / "bot's home"
        launches = []
        for index in order:
            browser = root / str(index) / directories[index] / names[index]
            browser.parent.mkdir(parents=True)
            shutil.copy2(probe_binary, browser)
            launcher = launcher_for(browser, home)
            launches.append((browser, launcher, launcher.read_bytes(), launcher.stat().st_mtime_ns))

        for browser, launcher, contents, mtime in reversed(launches):
            assert_own_browser(launcher, browser)
            assert launcher_for(browser, home) == launcher
            assert launcher.read_bytes() == contents
            assert launcher.stat().st_mtime_ns == mtime
        assert len({launcher for _, launcher, _, _ in launches}) == len(launches)


@macos
def test_CO2_CO4_home_reuses_launchers_after_browser_moves(probe_binary, tmp_path):
    home = tmp_path / "home"
    old_browser = tmp_path / "old browser"
    new_browser = tmp_path / "new browser's location"
    shutil.copy2(probe_binary, old_browser)
    assert_own_browser(launcher_for(old_browser, home), old_browser)
    old_browser.rename(new_browser)
    assert_own_browser(launcher_for(new_browser, home), new_browser)


@macos
def test_CO3_CO4_recreates_working_launcher_after_python_moves(probe_binary, tmp_path, monkeypatch):
    home = tmp_path / "home"
    old_python = tmp_path / "old Python"
    new_python = tmp_path / "new Python's location"
    old_python.write_text(f'#!/bin/sh\nexec {shlex.quote(_python)} "$@"\n')
    old_python.chmod(0o700)
    monkeypatch.setattr(sys, "executable", str(old_python))
    assert_own_browser(launcher_for(probe_binary, home), probe_binary)
    old_python.rename(new_python)
    monkeypatch.setattr(sys, "executable", str(new_python))
    assert_own_browser(launcher_for(probe_binary, home), probe_binary)


@macos
def test_CO3_CO4_recreates_working_launcher_after_package_moves(probe_binary, tmp_path):
    home = tmp_path / "home"
    old_package = tmp_path / "old package"
    new_package = tmp_path / "new package's location"
    relative_script = Path(chrome_own.__file__).relative_to(_source_root)
    shutil.copytree(
        _source_root / "autoclip", old_package / "autoclip",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    installed = tmp_path / "site-packages"
    (installed / "autoclip" / "post").mkdir(parents=True)
    (installed / "autoclip" / "__init__.py").touch()
    (installed / "autoclip" / "post" / "__init__.py").touch()

    def installed_launcher(package, search_path):
        output, _ = probe_output([
            _python, "-c",
            "import sys; from pathlib import Path; from autoclip.post import chrome_own; "
            "actual = Path(chrome_own.__file__).resolve(); expected = Path(sys.argv[3]).resolve(); "
            "assert actual == expected, (actual, expected); "
            "print(chrome_own.browser_path(sys.argv[1], sys.argv[2]))",
            str(probe_binary), str(home), str(package / relative_script),
        ], env={**os.environ, "PYTHONPATH": os.pathsep.join(map(str, search_path))})
        launcher = Path(output.decode().strip())
        assert launcher.parent == home / "launchers"
        return launcher

    for package in (old_package, new_package):
        for search_path in ((package,), (package, installed)):
            assert_own_browser(installed_launcher(package, search_path), probe_binary)
        if package == old_package:
            old_package.rename(new_package)


@macos
@pytest.mark.parametrize("damage", ["changed", "emptied", "non-executable"])
def test_CO3_CO4_repairs_damaged_launchers(probe_binary, tmp_path, damage):
    launcher = launcher_for(probe_binary, tmp_path)
    assert_own_browser(launcher, probe_binary)
    if damage == "changed":
        launcher.write_text("#!/bin/sh\nexit 42\n")
    elif damage == "emptied":
        launcher.write_bytes(b"")
    else:
        launcher.chmod(0o600)
    repaired = launcher_for(probe_binary, tmp_path)
    assert repaired.stat().st_mode & stat.S_IXUSR
    assert_own_browser(repaired, probe_binary)
