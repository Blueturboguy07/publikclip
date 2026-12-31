"""WB5 with a real, harmless subprocess in place of the browser installer."""
from contextlib import ExitStack
import json
from pathlib import Path
import tempfile

from hypothesis import Phase, given, seed, settings, strategies as st

from apphookkit import wait_for_file, wait_for_pid_exit
from wbkit import ANSWER_S, SLEEP_CHILD, app, child, guarded_app, owned_pid


@seed(5105)
@settings(max_examples=2, deadline=None, phases=(Phase.generate,))
@given(platform=st.sampled_from(("youtube", "instagram", "tiktok")))
def test_WB5_property_cancel_reaps_worker_and_download(platform):
    with tempfile.TemporaryDirectory(prefix="wb5-") as directory, child(SLEEP_CHILD) as unrelated, ExitStack() as stack:
        root = Path(directory)
        home = root / "home"
        marker = root / "downloading.json"
        env = {"WB_DOWNLOAD": str(marker)}
        started = app(home, "account-signin-start", "--platform", platform, **env)
        assert started["ok"], started
        session = ["--session", started["session_id"]]
        launcher, = json.loads(wait_for_file(marker.with_suffix(".worker"), timeout_s=ANSWER_S))
        stack.enter_context(owned_pid(launcher))
        download, worker = json.loads(wait_for_file(marker, timeout_s=ANSWER_S))
        if worker != launcher:
            stack.enter_context(owned_pid(worker))
        stack.enter_context(owned_pid(download))
        status = app(home, "account-signin-status", *session, **env)
        assert status["status"] == "downloading_browser", status
        assert not wait_for_pid_exit(download, timeout_s=0.1)
        assert unrelated.poll() is None
        session_pids = {launcher, worker, download}
        cancelled = guarded_app(home, "account-signin-cancel", *session,
                                pids=session_pids | {unrelated.pid}, **env)
        assert cancelled["ok"] and cancelled["cancelled"], cancelled
        assert unrelated.poll() is None
        remaining = {
            role: pid for role, pid in (("launcher", launcher), ("worker", worker), ("download", download))
            if not wait_for_pid_exit(pid, timeout_s=0.3)
        }
        assert not remaining, f"cancelled with sign-in processes still alive: {remaining}"
        assert app(home, "account-signin-status", *session, **env)["status"] == "cancelled"
