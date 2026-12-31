"""subprocess.run with a time limit that also holds when the command leaves children behind (rule HG1).

`subprocess.run(capture_output=True, timeout=...)` kills only the direct child and then reads the pipes until they
close. A grandchild (the python behind `uv run`) keeps them open, so on Windows the call never comes back. Here the
output goes to temporary files, nothing reads a pipe, and a timeout stops the whole process tree.
"""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
from typing import Any, Mapping, Sequence

KILL_WAIT_S = 10.0


def _descendants(root: int) -> list[int]:
    """Every process under `root`, also those in a session of their own (macOS and Linux)."""
    listed = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, timeout=KILL_WAIT_S, check=False).stdout
    children: dict[int, list[int]] = {}
    for line in listed.decode("ascii", "replace").splitlines():
        pid, ppid = (int(x) for x in line.split())
        children.setdefault(ppid, []).append(pid)
    found, queue = [], [root]
    while queue:
        below = children.get(queue.pop(), [])
        found += below
        queue += below
    return found


def _kill_quietly(send: Any, pid: int) -> None:
    try:
        send(pid, signal.SIGKILL)
    except OSError:  # it already ended
        pass


def kill_tree(proc: subprocess.Popen) -> None:
    """Stop `proc` and everything it started. Never raises and never waits longer than about 2 * KILL_WAIT_S."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=KILL_WAIT_S, check=False)
        else:
            below = _descendants(proc.pid)  # read first: a child whose parent is gone cannot be found
            _kill_quietly(os.killpg, proc.pid)  # run() starts the child as the leader of its own group
            for pid in below:
                _kill_quietly(os.kill, pid)
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass
    try:
        proc.wait(timeout=KILL_WAIT_S)
    except Exception:  # noqa: BLE001
        pass


def run(argv: Sequence[str], timeout: float, cwd: str | None = None, env: Mapping[str, str] | None = None,
        text: bool = True) -> subprocess.CompletedProcess:
    """Run `argv` and return its CompletedProcess (utf-8 text, or bytes with text=False). Raises TimeoutExpired
    after `timeout` seconds, with the whole tree stopped, and OSError when it cannot start."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(list(argv), cwd=cwd, env=dict(env) if env is not None else None,
                                stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=os.name != "nt")
        try:
            code = proc.wait(timeout=timeout)
        except BaseException:
            kill_tree(proc)
            raise

        def read(f: Any) -> Any:
            f.seek(0)
            data = f.read()
            return data.decode("utf-8", errors="replace").replace("\r\n", "\n") if text else data

        return subprocess.CompletedProcess(list(argv), code, read(out), read(err))
