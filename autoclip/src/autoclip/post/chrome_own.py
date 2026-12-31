"""macOS only: start Chrome so that it answers for itself (CO1 to CO4 in docs/INVARIANTS.md).

A program started by an app is, for macOS privacy checks, that app: whatever Chrome asks for (Bluetooth, managing
other apps) was asked in the name of PublikClip. `browser_path` returns a small launcher that starts the same Chrome
with the same arguments, pipes and process id, but responsible for itself. Any doubt gives the browser's own path.

Run as a script it is that launcher: `chrome_own.py BROWSER ARG...` replaces itself by the browser.
"""

from __future__ import annotations

import ctypes
import os
import shlex
import sys

_SETEXEC = 0x40  # POSIX_SPAWN_SETEXEC: replace this process, keep its id and its open pipes
_LAUNCHERS = "launchers"


def browser_path(browser: object, home: object = None) -> str:
    """The path to start `browser` with. Everywhere but on macOS, and on any problem, the browser itself."""
    path = str(browser)
    if sys.platform != "darwin":
        return path
    try:
        base = str(home or os.environ.get("AUTOCLIP_HOME") or os.path.join(os.path.expanduser("~"), ".autoclip"))
        folder = os.path.join(base, _LAUNCHERS)
        os.makedirs(folder, mode=0o700, exist_ok=True)
        q = shlex.quote
        script = (
            "#!/bin/sh\n"
            f"if [ -x {q(sys.executable)} ] && [ -f {q(os.path.abspath(__file__))} ]; then\n"
            f'  exec {q(sys.executable)} -S {q(os.path.abspath(__file__))} {q(path)} "$@"\n'
            "fi\n"
            f'exec {q(path)} "$@"\n'
        )
        # one launcher per browser and Python, so that two versions of the app do not rewrite each other's
        import hashlib

        out = os.path.join(folder, "browser-" + hashlib.sha256(script.encode()).hexdigest()[:12])
        try:
            with open(out, encoding="utf-8") as f:
                same = f.read() == script and os.fstat(f.fileno()).st_mode & 0o777 == 0o700  # damaged or loosened: write it again
        except OSError:
            same = False
        if not same:
            tmp = f"{out}.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(script)
            os.chmod(tmp, 0o700)
            os.replace(tmp, out)
        return out if os.access(out, os.X_OK) else path
    except Exception:
        return path


def _start(argv: list[str]) -> None:
    """Replace this process by argv[0]. Returns only when that failed."""
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        attr = ctypes.c_void_p()
        if lib.posix_spawnattr_init(ctypes.byref(attr)) == 0:
            lib.posix_spawnattr_setflags(ctypes.byref(attr), ctypes.c_short(_SETEXEC))
            if lib.responsibility_spawnattrs_setdisclaim(ctypes.byref(attr), 1) == 0:
                args = [os.fsencode(a) for a in argv]
                env = [k + b"=" + v for k, v in os.environb.items()]
                c_args = (ctypes.c_char_p * (len(args) + 1))(*args, None)
                c_env = (ctypes.c_char_p * (len(env) + 1))(*env, None)
                lib.posix_spawn(None, args[0], None, ctypes.byref(attr), c_args, c_env)
    except Exception:
        pass
    os.execv(argv[0], argv)


if __name__ == "__main__":
    _start(sys.argv[1:])
