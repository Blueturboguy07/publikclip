"""Real-process tests for llm._run_cli and CLI timeout cleanup."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import textwrap
import time

import pytest

from publikclip_pipeline.scoring import llm

SIMPLE_SCHEMA = {"type": "object", "required": ["ok"]}


def _pid_is_alive(pid: int) -> bool:
    """Cross-platform check for whether a PID is still alive (no os.kill(pid, 0) on Windows)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

    # Treat zombies as already dead (waiting briefly for OS init/reaper).
    try:
        proc = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        )
        stat_str = proc.stdout.strip()
        if not stat_str or stat_str.startswith("Z"):
            return False
    except (OSError, subprocess.TimeoutExpired):
        pass
    return True


def _wait_until_all_dead(pids: list[int], wait_s: float = 2.0) -> list[int]:
    """Wait briefly for OS reaping and return any PIDs that are still alive."""
    deadline = time.monotonic() + wait_s
    while True:
        alive = [pid for pid in pids if _pid_is_alive(pid)]
        if not alive or time.monotonic() >= deadline:
            return alive
        time.sleep(0.05)


def _force_cleanup_pids(pids: list[int]) -> None:
    """Best-effort cleanup used only inside finally blocks so failed tests never leak sleepers."""
    for pid in pids:
        if not _pid_is_alive(pid):
            continue
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=10,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
        else:
            try:
                os.kill(pid, 9)
            except OSError:
                pass


def _read_pid_file(path: Path) -> int | None:
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8").strip()
    return int(text) if text else None


def _read_pid_log(path: Path) -> list[int]:
    if not path.is_file():
        return []
    pids: list[int] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            pids.append(int(line))
    return pids


def _write_tree_scripts(tmp_path: Path, parent_waits_only: bool) -> tuple[Path, dict[str, Path]]:
    """Write real Python parent -> child -> grandchild scripts that all hold pipes and sleep 60 s."""
    pid_files = {
        "parent": tmp_path / "parent.pid",
        "child": tmp_path / "child.pid",
        "grandchild": tmp_path / "grandchild.pid",
    }

    grandchild_py = tmp_path / "grandchild.py"
    grandchild_py.write_text(
        textwrap.dedent(
            """\
            import os, sys, time
            from pathlib import Path

            pid_file = Path(sys.argv[1])
            pid_file.write_text(str(os.getpid()), encoding="utf-8")
            sys.stdout.write("grandchild ready\\n")
            sys.stdout.flush()
            sys.stderr.write("grandchild err ready\\n")
            sys.stderr.flush()
            time.sleep(60)
            """
        ),
        encoding="utf-8",
    )

    child_py = tmp_path / "child.py"
    child_py.write_text(
        textwrap.dedent(
            """\
            import os, subprocess, sys, time
            from pathlib import Path

            child_pid_file = Path(sys.argv[1])
            grandchild_script = sys.argv[2]
            grandchild_pid_file = sys.argv[3]
            child_pid_file.write_text(str(os.getpid()), encoding="utf-8")
            grandchild = subprocess.Popen([sys.executable, grandchild_script, grandchild_pid_file])
            sys.stdout.write("child ready\\n")
            sys.stdout.flush()
            sys.stderr.write("child err ready\\n")
            sys.stderr.flush()
            time.sleep(60)
            grandchild.wait()
            """
        ),
        encoding="utf-8",
    )

    parent_tail = "child.wait()\n" if parent_waits_only else "time.sleep(60)\nchild.wait()\n"
    parent_py = tmp_path / "parent.py"
    parent_py.write_text(
        textwrap.dedent(
            """\
            import os, subprocess, sys, time
            from pathlib import Path

            parent_pid_file = Path(sys.argv[1])
            child_script = sys.argv[2]
            child_pid_file = sys.argv[3]
            grandchild_script = sys.argv[4]
            grandchild_pid_file = sys.argv[5]
            parent_pid_file.write_text(str(os.getpid()), encoding="utf-8")
            child = subprocess.Popen([
                sys.executable,
                child_script,
                child_pid_file,
                grandchild_script,
                grandchild_pid_file,
            ])
            sys.stdout.write("parent ready\\n")
            sys.stdout.flush()
            sys.stderr.write("parent err ready\\n")
            sys.stderr.flush()
            """
        )
        + parent_tail,
        encoding="utf-8",
    )

    return parent_py, pid_files


def _tree_cmd(parent_py: Path, tmp_path: Path, pid_files: dict[str, Path]) -> list[str]:
    return [
        sys.executable,
        str(parent_py),
        str(pid_files["parent"]),
        str(tmp_path / "child.py"),
        str(pid_files["child"]),
        str(tmp_path / "grandchild.py"),
        str(pid_files["grandchild"]),
    ]


def _write_hanging_fake_cli(tmp_path: Path, name: str) -> Path:
    """Create a real executable fake CLI (POSIX sh wrapper or Windows .cmd) that spawns a
    sleeping child holding stdout/stderr pipes and hangs for 60 s."""
    child_py = tmp_path / f"{name}_child.py"
    child_py.write_text(
        textwrap.dedent(
            """\
            import os, sys, time
            from pathlib import Path

            with Path(os.environ["FAKE_CLI_PID_LOG"]).open("a", encoding="utf-8") as fh:
                fh.write(f"{os.getpid()}\\n")
                fh.flush()
            sys.stdout.write("fake cli child ready\\n")
            sys.stdout.flush()
            time.sleep(60)
            """
        ),
        encoding="utf-8",
    )

    main_py = tmp_path / f"{name}_main.py"
    main_py.write_text(
        textwrap.dedent(
            f"""\
            import os, subprocess, sys, time
            from pathlib import Path

            with Path(os.environ["FAKE_CLI_PID_LOG"]).open("a", encoding="utf-8") as fh:
                fh.write(f"{{os.getpid()}}\\n")
                fh.flush()
            with Path(os.environ["FAKE_CLI_CWD_LOG"]).open("a", encoding="utf-8") as fh:
                fh.write(f"{{os.getcwd()}}\\n")
                fh.flush()
            child = subprocess.Popen([sys.executable, {str(child_py)!r}])
            sys.stdout.write("fake cli parent ready\\n")
            sys.stdout.flush()
            time.sleep(60)
            child.wait()
            """
        ),
        encoding="utf-8",
    )

    if os.name == "nt":
        wrapper = tmp_path / f"{name}.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{main_py}" %*\r\n',
            encoding="utf-8",
        )
        return wrapper

    wrapper = tmp_path / name
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{main_py}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return wrapper


def test_run_cli_normal_answer_respects_cwd_and_env(tmp_path: Path) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    script = textwrap.dedent(
        """\
        import json, os, sys
        body = sys.stdin.buffer.read().decode("utf-8")
        out = {
            "received": body,
            "cwd": os.getcwd(),
            "flag": os.environ.get("RUN_CLI_TEST_FLAG"),
        }
        sys.stdout.buffer.write(json.dumps(out).encode("utf-8"))
        sys.stderr.buffer.write(b"stderr note\\n")
        """
    )
    env = dict(os.environ)
    env["RUN_CLI_TEST_FLAG"] = "present-42"

    res = llm._run_cli(
        [sys.executable, "-c", script],
        input="hello world",
        timeout=15.0,
        cwd=str(workdir),
        env=env,
    )

    assert res.returncode == 0
    payload = json.loads(res.stdout)
    assert payload["received"] == "hello world"
    assert Path(payload["cwd"]).resolve() == workdir.resolve()
    assert payload["flag"] == "present-42"
    assert "stderr note" in res.stderr


def test_run_cli_stdin_non_english_emoji_and_over_2mb(tmp_path: Path) -> None:
    unit = "日本語テスト مرحبا بالعالم Привет мир नमस्ते दुनिया café 🔥🎬🚀✨\n"
    unit_bytes = len(unit.encode("utf-8"))
    target_bytes = 2 * 1024 * 1024 + 4096
    repeats = (target_bytes // unit_bytes) + 1
    big_input = unit * repeats
    raw_bytes = big_input.encode("utf-8")
    assert len(raw_bytes) > 2 * 1024 * 1024
    expected_sha = hashlib.sha256(raw_bytes).hexdigest()

    script = textwrap.dedent(
        """\
        import hashlib, json, sys
        raw = sys.stdin.buffer.read()
        text = raw.decode("utf-8")
        info = {
            "bytes": len(raw),
            "chars": len(text),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "head": text[:40],
            "tail": text[-40:],
        }
        sys.stdout.buffer.write(json.dumps(info, ensure_ascii=False).encode("utf-8"))
        """
    )

    res = llm._run_cli(
        [sys.executable, "-c", script],
        input=big_input,
        timeout=20.0,
        cwd=str(tmp_path),
        env=dict(os.environ),
    )

    assert res.returncode == 0
    info = json.loads(res.stdout)
    assert info["bytes"] == len(raw_bytes)
    assert info["chars"] == len(big_input)
    assert info["sha256"] == expected_sha
    assert info["head"] == big_input[:40]
    assert info["tail"] == big_input[-40:]


def test_run_cli_big_stdout_and_stderr_simultaneously(tmp_path: Path) -> None:
    chunks = 128
    chunk_size = 4096
    script = textwrap.dedent(
        f"""\
        import sys
        out_chunk = ("O" * {chunk_size - 1} + "\\n").encode("ascii")
        err_chunk = ("E" * {chunk_size - 1} + "\\n").encode("ascii")
        for _ in range({chunks}):
            sys.stdout.buffer.write(out_chunk)
            sys.stdout.buffer.flush()
            sys.stderr.buffer.write(err_chunk)
            sys.stderr.buffer.flush()
        """
    )

    res = llm._run_cli(
        [sys.executable, "-c", script],
        input="",
        timeout=20.0,
        cwd=str(tmp_path),
        env=dict(os.environ),
    )

    expected_len = chunks * chunk_size
    assert res.returncode == 0
    assert len(res.stdout) == expected_len
    assert len(res.stderr) == expected_len
    assert res.stdout.startswith("O" * 32) and res.stdout.endswith("O\n")
    assert res.stderr.startswith("E" * 32) and res.stderr.endswith("E\n")


@pytest.mark.parametrize("code", [1, 2, 42, 127])
def test_run_cli_preserves_exit_code_and_streams(tmp_path: Path, code: int) -> None:
    script = textwrap.dedent(
        f"""\
        import sys
        sys.stdout.buffer.write(b"out-for-{code}\\n")
        sys.stderr.buffer.write(b"err-for-{code}\\n")
        sys.exit({code})
        """
    )

    res = llm._run_cli(
        [sys.executable, "-c", script],
        input="",
        timeout=15.0,
        cwd=str(tmp_path),
        env=dict(os.environ),
    )

    assert res.returncode == code
    assert f"out-for-{code}" in res.stdout
    assert f"err-for-{code}" in res.stderr


def test_run_cli_invalid_utf8_output_does_not_crash(tmp_path: Path) -> None:
    script = textwrap.dedent(
        """\
        import sys
        sys.stdout.buffer.write(b"stdout-ok-\\xff\\xfe\\x80-end\\n")
        sys.stderr.buffer.write(b"stderr-ok-\\xc3\\x28\\xfe-end\\n")
        """
    )

    res = llm._run_cli(
        [sys.executable, "-c", script],
        input="",
        timeout=15.0,
        cwd=str(tmp_path),
        env=dict(os.environ),
    )

    assert res.returncode == 0
    assert "stdout-ok-" in res.stdout and "-end" in res.stdout
    assert "\ufffd" in res.stdout
    assert "stderr-ok-" in res.stderr and "-end" in res.stderr
    assert "\ufffd" in res.stderr


def test_run_cli_nonexistent_command_raises_oserror(tmp_path: Path) -> None:
    missing_cmd = str(tmp_path / "definitely-missing-cli-binary-99999")
    with pytest.raises(OSError):
        llm._run_cli(
            [missing_cmd],
            input="",
            timeout=10.0,
            cwd=str(tmp_path),
            env=dict(os.environ),
        )


@pytest.mark.parametrize("parent_waits_only", [False, True], ids=["all_sleep", "parent_waits_only"])
def test_run_cli_timeout_kills_parent_child_grandchild_and_keeps_sibling_alive(
    tmp_path: Path,
    parent_waits_only: bool,
) -> None:
    parent_py, pid_files = _write_tree_scripts(tmp_path, parent_waits_only=parent_waits_only)
    cmd = _tree_cmd(parent_py, tmp_path, pid_files)

    # Start an unrelated sibling process right next to the timed-out command.
    sibling = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pids_to_clean: list[int] = []
    timeout_s = 2.0

    try:
        assert sibling.poll() is None and _pid_is_alive(sibling.pid)
        t0 = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            llm._run_cli(
                cmd,
                input="",
                timeout=timeout_s,
                cwd=str(tmp_path),
                env=dict(os.environ),
            )
        elapsed = time.monotonic() - t0
        assert elapsed < timeout_s + 15.0, f"_run_cli took {elapsed:.2f}s (limit {timeout_s + 15.0}s)"

        recorded = {role: _read_pid_file(path) for role, path in pid_files.items()}
        pids_to_clean = [pid for pid in recorded.values() if pid is not None]
        assert all(pid is not None for pid in recorded.values()), (
            f"all three processes must have started before timeout; got {recorded!r}"
        )

        still_alive = _wait_until_all_dead(pids_to_clean, wait_s=2.0)
        assert not still_alive, f"process tree leaked live PIDs after timeout: {still_alive!r} ({recorded!r})"

        assert sibling.poll() is None and _pid_is_alive(sibling.pid), (
            "unrelated sibling process must stay alive when _run_cli stops its target tree"
        )
    finally:
        _force_cleanup_pids(pids_to_clean)
        try:
            sibling.kill()
        except OSError:
            pass
        try:
            sibling.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def test_run_cli_exception_while_waiting_kills_tree_and_propagates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    parent_py, pid_files = _write_tree_scripts(tmp_path, parent_waits_only=False)
    cmd = _tree_cmd(parent_py, tmp_path, pid_files)

    real_communicate = subprocess.Popen.communicate
    interrupted = False

    def interrupting_communicate(self, *args, **kwargs):
        nonlocal interrupted
        if not interrupted and getattr(self, "args", None) == cmd:
            # Wait until the grandchild is actually alive before raising KeyboardInterrupt.
            deadline = time.monotonic() + 10.0
            while not pid_files["grandchild"].is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            interrupted = True
            raise KeyboardInterrupt("simulated interrupt while waiting")
        return real_communicate(self, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "communicate", interrupting_communicate)

    pids_to_clean: list[int] = []
    try:
        t0 = time.monotonic()
        with pytest.raises(KeyboardInterrupt, match="simulated interrupt while waiting"):
            llm._run_cli(
                cmd,
                input="",
                timeout=30.0,
                cwd=str(tmp_path),
                env=dict(os.environ),
            )
        elapsed = time.monotonic() - t0
        assert elapsed < 15.0

        recorded = {role: _read_pid_file(path) for role, path in pid_files.items()}
        pids_to_clean = [pid for pid in recorded.values() if pid is not None]
        assert all(pid is not None for pid in recorded.values()), (
            f"all three processes must have started before interrupt; got {recorded!r}"
        )

        still_alive = _wait_until_all_dead(pids_to_clean, wait_s=2.0)
        assert not still_alive, f"process tree leaked live PIDs after KeyboardInterrupt: {still_alive!r}"
    finally:
        _force_cleanup_pids(pids_to_clean)


def test_gemini_cli_client_real_hanging_cli_ends_with_llm_error_and_leaves_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for key in list(os.environ):
        if key.startswith("GOOGLE_") or key in {
            "PUBLIKCLIP_GEMINI_KEY_DIR",
            "PUBLIKCLIP_GEMINI_CLI_MODEL",
        }:
            monkeypatch.delenv(key, raising=False)
    llm.GeminiCliClient._missing.clear()

    pid_log = tmp_path / "gemini_pids.log"
    cwd_log = tmp_path / "gemini_cwds.log"
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    fake_cli = _write_hanging_fake_cli(tmp_path, "fake_gemini_hang")

    monkeypatch.setenv("FAKE_CLI_PID_LOG", str(pid_log))
    monkeypatch.setenv("FAKE_CLI_CWD_LOG", str(cwd_log))
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: str(fake_cli))
    monkeypatch.setattr(llm, "GEMINI_CLI_TIMEOUT", 1.5)

    client = llm.GeminiCliClient()
    pids: list[int] = []
    try:
        with pytest.raises(llm.LlmError) as exc_info:
            client.generate_json("hang gemini", SIMPLE_SCHEMA)
        msg = str(exc_info.value)
        assert "no answer within" in msg.lower()
        assert llm.GEMINI_CLI_MODEL_LARGE in msg
        assert llm.GEMINI_CLI_FALLBACK_MODEL in msg

        pids = _read_pid_log(pid_log)
        assert len(pids) >= 8, f"expected parent + child PIDs across 4 tries, got {pids!r}"
        still_alive = _wait_until_all_dead(pids, wait_s=2.0)
        assert not still_alive, f"GeminiCliClient left live processes behind: {still_alive!r}"

        cwds = [Path(line.strip()) for line in cwd_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(cwds) == 4
        assert all(not d.exists() for d in cwds), f"temp working folders left behind: {cwds!r}"
        assert list(cache_dir.iterdir()) == []
    finally:
        llm.GeminiCliClient._missing.clear()
        _force_cleanup_pids(_read_pid_log(pid_log))


def test_claude_client_real_hanging_cli_ends_with_llm_error_and_leaves_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    pid_log = tmp_path / "claude_pids.log"
    cwd_log = tmp_path / "claude_cwds.log"
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    home_dir = tmp_path / "publikclip_home"
    home_dir.mkdir()
    fake_cli = _write_hanging_fake_cli(tmp_path, "fake_claude_hang")

    monkeypatch.setenv("FAKE_CLI_PID_LOG", str(pid_log))
    monkeypatch.setenv("FAKE_CLI_CWD_LOG", str(cwd_log))
    monkeypatch.setenv("PUBLIKCLIP_HOME", str(home_dir))
    monkeypatch.setenv("PUBLIKCLIP_NO_CLAUDE_FALLBACK", "1")
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "claude_bin", lambda: str(fake_cli))
    monkeypatch.setattr(llm, "CLAUDE_TIMEOUT", 1.5)

    client = llm.ClaudeClient()
    pids: list[int] = []
    try:
        with pytest.raises(llm.LlmError) as exc_info:
            client.generate_json("hang claude", SIMPLE_SCHEMA)
        msg = str(exc_info.value)
        assert "did not answer within" in msg.lower()

        pids = _read_pid_log(pid_log)
        assert len(pids) >= 2, f"expected parent + child PIDs, got {pids!r}"
        still_alive = _wait_until_all_dead(pids, wait_s=2.0)
        assert not still_alive, f"ClaudeClient left live processes behind: {still_alive!r}"

        cwds = [Path(line.strip()) for line in cwd_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(cwds) == 1
        assert all(not d.exists() for d in cwds), f"temp working folder left behind: {cwds!r}"
        assert list(cache_dir.iterdir()) == []
    finally:
        _force_cleanup_pids(_read_pid_log(pid_log))


@pytest.mark.skipif(os.name != "nt", reason="Windows .cmd wrapper test")
def test_run_cli_windows_cmd_wrapper_timeout_kills_python_tree(tmp_path: Path) -> None:
    parent_py, pid_files = _write_tree_scripts(tmp_path, parent_waits_only=False)
    cmd_wrapper = tmp_path / "launch_tree.cmd"
    cmd_wrapper.write_text(
        "@echo off\r\n"
        f'"{sys.executable}" "{parent_py}" '
        f'"{pid_files["parent"]}" "{tmp_path / "child.py"}" "{pid_files["child"]}" '
        f'"{tmp_path / "grandchild.py"}" "{pid_files["grandchild"]}"\r\n',
        encoding="utf-8",
    )

    pids_to_clean: list[int] = []
    timeout_s = 2.5
    try:
        t0 = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            llm._run_cli(
                [str(cmd_wrapper)],
                input="",
                timeout=timeout_s,
                cwd=str(tmp_path),
                env=dict(os.environ),
            )
        elapsed = time.monotonic() - t0
        assert elapsed < timeout_s + 15.0

        recorded = {role: _read_pid_file(path) for role, path in pid_files.items()}
        pids_to_clean = [pid for pid in recorded.values() if pid is not None]
        assert all(pid is not None for pid in recorded.values()), (
            f"all three python processes under .cmd must have started; got {recorded!r}"
        )

        still_alive = _wait_until_all_dead(pids_to_clean, wait_s=2.0)
        assert not still_alive, f"Windows .cmd wrapper leaked live PIDs: {still_alive!r}"
    finally:
        _force_cleanup_pids(pids_to_clean)
