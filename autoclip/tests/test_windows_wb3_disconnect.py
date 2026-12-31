"""WB3 account removal against a profile with Windows delete sharing denied."""
from contextlib import ExitStack, closing, contextmanager
import ctypes
import os
from pathlib import Path
import sqlite3
import tempfile

from hypothesis import Phase, given, seed, settings, strategies as st

from abkit import seed_profile_dir, snapshot_dir
from wbkit import app


@contextmanager
def locked_profile(profile, file):
    if os.name != "nt":
        yield {"WB_LOCK_FILE": str(file)}
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (
        ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
        ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
    )
    create.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = (ctypes.c_void_p,)
    with ExitStack() as handles:
        for path, flags in ((profile, 0x02000000), (file, 0)):
            # Share read and write, excluding FILE_SHARE_DELETE.
            handle = create(str(path), 0x80000000, 3, None, 3, flags, None)
            if handle == ctypes.c_void_p(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            handles.callback(kernel.CloseHandle, handle)
        yield {}


def stored_rows(home):
    with closing(sqlite3.connect((home / "state.db").as_uri() + "?mode=ro", uri=True)) as state:
        return tuple(state.iterdump())


@seed(5103)
@settings(max_examples=2, deadline=None, phases=(Phase.generate,))
@given(handle=st.from_regex(r"creator_[a-z]{3,7}", fullmatch=True))
def test_WB3_property_busy_profile_removal_is_atomic_and_retryable(handle):
    with tempfile.TemporaryDirectory(prefix="wb3-") as directory:
        home = Path(directory).resolve()
        result = app(home, "account-add", "--platform", "instagram", "--handle", handle)
        assert result["ok"], result
        account = result["account"]["id"]
        checked = app(home, "account-check", "--id", account)
        assert checked["ok"] and checked["state"] == "not_connected", checked
        profile = seed_profile_dir(home, f"profiles/{account}")
        locked = profile / "Default" / "Preferences"
        (profile / "Default" / "History").write_bytes(b"saved browser history")
        resumed = app(home, "account-resume", "--id", account)
        assert resumed["ok"], resumed

        accounts = home / "accounts.yaml"
        expected = (accounts.read_bytes(), stored_rows(home), snapshot_dir(profile))
        remove = ("account-remove", "--id", account, "--purge")
        with locked_profile(profile, locked) as env:
            busy = app(home, *remove, **env)

        problems = []
        if busy["ok"] or busy.get("code") != "profile_busy":
            problems.append(f"expected profile_busy, got {busy}")
        actual = (accounts.read_bytes(), stored_rows(home), snapshot_dir(profile))
        for name, before, after in zip(("accounts", "stored rows", "profile"), expected, actual):
            if before != after:
                problems.append(f"{name} changed during the busy attempt")
        retried = app(home, *remove)
        if not retried["ok"]:
            problems.append(f"retry failed: {retried}")
        if any(row["id"] == account for row in app(home, "status")["accounts"]):
            problems.append("the account row is still present after retry")
        if profile.exists():
            problems.append("the saved profile is still in place after retry")
        assert not problems, "\n".join(problems)
