"""WB1 through a real loop supervisor and worker for each isolated home."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile

from hypothesis import Phase, example, given, seed, settings, strategies as st

from apphookkit import wait_for_file, wait_for_pid_exit
from wbkit import ANSWER_S, EXIT_S, app, child, env_for, guarded_app, owned_pid


@seed(5101)
@settings(max_examples=1, deadline=None, phases=(Phase.explicit, Phase.generate))
@example(tag="O'Neil 50%", env_first=True)
@given(
    tag=st.text(alphabet="abcé012 &()", min_size=2, max_size=9).map(lambda s: "home " + s + " end"),
    env_first=st.booleans(),
)
def test_WB1_property_real_loops_are_home_scoped(tag, env_first):
    with tempfile.TemporaryDirectory(prefix="wb1-") as directory, ExitStack() as stack:
        root = Path(directory).resolve()
        loops = []
        for mode in (("env", "flag") if env_first else ("flag", "env")):
            home = root / (tag if mode == "flag" else f"{tag} other")
            home.mkdir()
            supervisor_marker = root / f"{mode}-supervisor.pid"
            worker_marker = root / f"{mode}-worker.pid"
            env = env_for(home, WB_LOOP_WORKER=str(worker_marker), WB_LOOP_SUPERVISOR=str(supervisor_marker))
            argv = [sys.executable, "-m", "autoclip", "loop"]
            if mode == "flag":
                env["AUTOCLIP_HOME"] = str(root / "unused-env-home")
                argv += ["--home", str(home)]
            supervisor = stack.enter_context(child(argv, env=env, start_new_session=os.name != "nt"))
            supervisor_pid, _ = json.loads(wait_for_file(supervisor_marker, timeout_s=ANSWER_S))
            worker, worker_parent = json.loads(wait_for_file(worker_marker, timeout_s=ANSWER_S))
            stack.enter_context(owned_pid(worker))
            assert supervisor.poll() is None and not wait_for_pid_exit(worker, timeout_s=0.1)
            assert worker_parent > 1
            if os.name != "nt":
                assert worker_parent == supervisor.pid
            pids = {supervisor.pid, supervisor_pid, worker, worker_parent}
            loops.append((home, supervisor, worker, pids, worker_marker))

        empty = root / "unused-env-home"
        all_pids = set.union(*(loop[3] for loop in loops))
        assert app(empty, "status")["bot"]["running"] is False
        assert guarded_app(empty, "bot-stop", pids=all_pids)["ok"] is True

        problems = []
        # Exercise both stops even if recognition fails in one launch mode.
        for index, (home, supervisor, worker, pids, marker) in enumerate(loops):
            bot = app(home, "status")["bot"]
            if bot["running"] is not True or bot.get("pid") not in pids:
                problems.append(f"{home.name}: status {bot}")
            reply = guarded_app(home, "bot-stop", pids=all_pids)
            if not reply["ok"]:
                problems.append(f"{home.name}: stop {reply}")
            if not wait_for_pid_exit(supervisor.pid, timeout_s=EXIT_S, proc=supervisor):
                problems.append(f"{home.name}: supervisor {supervisor.pid} is alive")
            for pid in pids - {supervisor.pid}:
                if not wait_for_pid_exit(pid, timeout_s=EXIT_S):
                    problems.append(f"{home.name}: loop process {pid} is alive")
            if app(home, "status")["bot"]["running"] is not False:
                problems.append(f"{home.name}: status still running after stop")
            if json.loads(marker.read_text(encoding="ascii"))[0] != worker:
                problems.append(f"{home.name}: a new worker started after stop")
            for other, other_supervisor, other_worker, _, _ in loops[index + 1:]:
                assert other_supervisor.poll() is None, f"stopped supervisor for {other}"
                assert not wait_for_pid_exit(other_worker, timeout_s=0.1), f"stopped worker for {other}"
        assert not problems, "\n".join(problems)
