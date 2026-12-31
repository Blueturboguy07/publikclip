"""Only stand in for dependencies outside the bot's lifecycle and CLI."""
import errno
import json
import locale
import os
from pathlib import Path
import re
import runpy
import socket
import subprocess
import sys


def blocked(*args, **kwargs):
    raise OSError("External network and real browsers are disabled in these tests")


def install():
    runpy.run_path(str(Path(__file__).parents[1] / "app_hooks_site_hook" / "sitecustomize.py"))
    socket.getaddrinfo = blocked
    socket.create_connection = blocked
    socket.socket.connect = blocked

    for verb, variable in (("loop", "WB_LOOP_SUPERVISOR"), ("loop-worker", "WB_LOOP_WORKER")):
        marker = os.environ.get(variable)
        if marker and verb in sys.argv[1:]:
            write_marker(Path(marker), os.getpid(), os.getppid())
    allowed_pids = os.environ.get("WB_ALLOWED_PIDS")
    if allowed_pids is not None:
        guard_process_operations({int(pid) for pid in allowed_pids.split(",") if pid})

    lock_file = os.environ.get("WB_LOCK_FILE")
    if lock_file:
        emulate_sharing_violation(Path(lock_file))

    if os.environ.get("WB_CP1252"):
        locale.getencoding = lambda: "cp1252"

    download = os.environ.get("WB_DOWNLOAD")
    if download:
        from autoclip.post import browser

        browser.find_chrome_executable = lambda *args, **kwargs: None
        browser.find_edge_executable = lambda *args, **kwargs: None
        browser.find_playwright_chromium = lambda *args, **kwargs: None
        browser.open_profile = blocked
        browser._installer_command = lambda *args, **kwargs: [
            sys._base_executable, "-S", "-c",
            "import json, os, sys, time; from pathlib import Path; "
            "p = Path(sys.argv[1]); tmp = p.with_suffix('.tmp'); "
            "tmp.write_text(json.dumps([os.getpid(), os.getppid()]), encoding='ascii'); "
            "tmp.replace(p); print('Downloading Chromium', flush=True); time.sleep(600)",
            download,
        ]
        # Fail closed in case another installer entry point is used.
        def prevent_real_install(event, args):
            if event == "subprocess.Popen":
                command = args[1]
                if "install chromium" in str(command) or (
                    isinstance(command, (list, tuple)) and {"install", "chromium"} <= set(command)
                ):
                    raise RuntimeError("Real browser installation is blocked")

        sys.addaudithook(prevent_real_install)
        record_child_launch(Path(download).with_suffix(".worker"))


def write_marker(path, *pids):
    temp = path.with_suffix(f".{os.getpid()}.tmp")
    temp.write_text(json.dumps(pids), encoding="ascii")
    temp.replace(path)


def record_child_launch(marker):
    class ObservedPopen(subprocess.Popen):
        def __init__(self, args, *other, **kwargs):
            super().__init__(args, *other, **kwargs)
            if isinstance(args, (list, tuple)) and "_signin_worker" in args:
                write_marker(marker, self.pid)

    subprocess.Popen = ObservedPopen


_MUTATING_SCHEDULED_TASK_RE = re.compile(
    r"\b(?:Stop|Register|Start|Unregister|Set|Disable|Enable)-ScheduledTask\b",
    re.I,
)


def _command_text(command):
    if command is None:
        return ""
    if isinstance(command, (bytes, bytearray)):
        return os.fsdecode(command)
    if isinstance(command, os.PathLike):
        return os.fsdecode(command)
    if isinstance(command, (list, tuple)):
        return " ".join(
            os.fsdecode(part) if isinstance(part, (str, bytes, bytearray, os.PathLike)) else str(part)
            for part in command
        )
    return str(command)


def _first_command_token(command):
    if command is None:
        return ""
    if isinstance(command, (bytes, bytearray)):
        command = os.fsdecode(command)
    if isinstance(command, os.PathLike):
        return os.fsdecode(command)
    if isinstance(command, (list, tuple)):
        if not command:
            return ""
        first = command[0]
        return os.fsdecode(first) if isinstance(first, (str, bytes, bytearray, os.PathLike)) else str(first)
    text = str(command).lstrip()
    if not text:
        return ""
    if text[0] in ('"', "'"):
        quote = text[0]
        end = text.find(quote, 1)
        return text[1:end] if end != -1 else text[1:]
    return text.split(None, 1)[0]


def _executable_stem(executable, command):
    raw = os.fsdecode(executable) if executable is not None else ""
    if not raw.strip():
        raw = _first_command_token(command)
    raw = raw.strip().strip("\"'")
    if not raw:
        return ""
    base = re.split(r"[/\\]", raw)[-1]
    return Path(base).stem.lower()


def _taskkill_pids(text):
    flags = list(re.finditer(r"(?:^|[\s\"'])[-/]PID(?=$|[\s\"':=])", text, flags=re.I))
    if not flags:
        return None
    pids = []
    for match in flags:
        num = re.match(r"[\s\"':=]+(\d+)(?=$|[\s\"'])", text[match.end():])
        if not num:
            return None
        pids.append(int(num.group(1)))
    return pids


def make_process_guard(allowed, deny):
    def audit(event, args):
        if event in ("os.kill", "os.killpg") and args[1] and args[0] not in allowed:
            deny(f"Process {args[0]} was outside the test's PID allowlist")
        if event == "subprocess.Popen":
            executable, command, _, _ = args
            name = _executable_stem(executable, command)
            text = _command_text(command)
            if name == "schtasks" or _MUTATING_SCHEDULED_TASK_RE.search(text):
                deny("A real scheduled task operation was attempted")
            if name == "taskkill":
                pids = _taskkill_pids(text)
                if not pids or any(pid not in allowed for pid in pids):
                    deny(f"taskkill command was outside the test's PID allowlist: {command}")

    return audit


def guard_process_operations(allowed):
    def deny(message):
        Path(os.environ["WB_DENIED_PROCESS"]).write_text(message, encoding="utf-8")
        raise PermissionError(message)

    sys.addaudithook(make_process_guard(allowed, deny))


def emulate_sharing_violation(locked):
    """Windows sharing violation for delete/rename on POSIX, including rmtree dir_fd."""
    def wrap(operation, *, parents):
        def mutate(source, *args, **kwargs):
            source_path = Path(os.fsdecode(source))
            if kwargs.get("dir_fd") is not None:
                # POSIX rmtree opens a directory fd and unlinks children by basename.
                denied = source_path.name == locked.name
            else:
                source_path = source_path.resolve()
                denied = source_path == locked or (parents and source_path in locked.parents)
            if denied:
                raise PermissionError(errno.EACCES, "Simulated Windows sharing violation", source)
            return operation(source, *args, **kwargs)
        return mutate

    os.unlink = wrap(os.unlink, parents=False)
    os.remove = wrap(os.remove, parents=False)
    os.rename = wrap(os.rename, parents=True)
    os.replace = wrap(os.replace, parents=True)


if os.environ.get("WB_TEST") == "1":
    install()
