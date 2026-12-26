"""Agent environment on Windows, and content verdicts that are not code faults.

Written from the spec only (never from the fixer or selfheal implementation).

1. The environment handed to the agent runner stays minimal, but carries the Windows variables a child process needs
   (SystemRoot, windir, ComSpec, ...) when the parent has them. Secrets and every other variable never pass.
2. A captured failure whose text holds a content verdict marker ("no clip passed the profile rules", "originality_",
   ...) is recorded but never counts toward the identical-failures lane mute, is never picked by the fixer's
   candidate selection, and `autoclip fixes run --sig <verdict sig>` says so and exits 2 without starting an agent.

Real git on temp repos; the coding agent and the test suite are the fakes from selfimprovekit. The CLI is driven
through `autoclip.cli.main`.
"""
from __future__ import annotations

import importlib
import json
import os
from datetime import timedelta
from types import SimpleNamespace

import pytest

from selfimprovekit import (AGENT_EDIT, EM_DASH, GREEN, NOW, FakeAgent, FakeTests, FixWorld, all_log_text, capture_n,
                            needs_you_text, raised, set_status, sig_row)

INCIDENT = "publikclip failed: autoclip: no clip passed the profile rules (clip 0: originality_two_layer_share)"

# one realistic message per verdict marker in the spec
VERDICT_MESSAGES = [
    INCIDENT,
    "publikclip failed: autoclip: no music clip passed the profile rules (clip 2: banned hashtag #fyp)",
    "publikclip failed: autoclip: no speech was found in the source video",
    "publikclip failed: autoclip: clip 3 rejected, originality_hook_overlap above the limit",
    "publikclip failed: autoclip: brief_violation: the brief forbids showing the product name in the first second",
    "publikclip failed: autoclip: clip 1 uses a banned hashtag (#sponsored)",
]

# the Windows variables the spec lists, with realistic values
WINDOWS_VARS = {
    "SystemRoot": r"C:\Windows",
    "windir": r"C:\Windows",
    "ComSpec": r"C:\Windows\system32\cmd.exe",
    "PATHEXT": ".COM;.EXE;.BAT;.CMD;.VBS;.JS",
    "TMP": r"C:\Users\pc\AppData\Local\Temp",
    "APPDATA": r"C:\Users\pc\AppData\Roaming",
    "LOCALAPPDATA": r"C:\Users\pc\AppData\Local",
    "HOMEDRIVE": "C:",
    "HOMEPATH": r"\Users\pc",
    "ProgramFiles": r"C:\Program Files",
    "ProgramFiles(x86)": r"C:\Program Files (x86)",
    "ProgramData": r"C:\ProgramData",
    "SystemDrive": "C:",
    "NUMBER_OF_PROCESSORS": "8",
    "PROCESSOR_ARCHITECTURE": "AMD64",
    "OS": "Windows_NT",
}
OLD_PASSED = {"PATH": r"C:\Windows\system32;C:\Tools", "HOME": r"C:\Users\pc", "USERPROFILE": r"C:\Users\pc",
              "TEMP": r"C:\Users\pc\AppData\Local\Temp"}
GIT_VARS = {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT", "GIT_ALLOW_PROTOCOL"}
SECRETS = {
    "ANTHROPIC_API_KEY": "sk-ant-planted-1234567890",
    "OPENAI_API_KEY": "sk-planted-openai-1234567890",
    "GITHUB_TOKEN": "ghp_plantedplantedplantedplantedplanted12",
    "GH_TOKEN": "gho_plantedplantedplantedplantedplanted12",
    "AWS_SECRET_ACCESS_KEY": "planted-aws-secret-value",
    "AWS_ACCESS_KEY_ID": "AKIAPLANTEDPLANTED12",
    "CLAUDE_CODE_OAUTH_TOKEN": "planted-oauth-token",
    "NPM_TOKEN": "planted-npm-token",
    "DATABASE_URL": "postgres://planted:planted@db.example/x",
    "SESSION_COOKIE": "sessionid=planted",
    "COMPUTERNAME": "PLANTED-PC",
    "USERNAME": "planteduser",
    "USERDOMAIN": "PLANTEDDOMAIN",
    "PSModulePath": r"C:\planted\modules",
}


# ---------------------------------------------------------------------------------------------------------
# harness
# ---------------------------------------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def not_in_loop(monkeypatch):
    monkeypatch.delenv("AUTOCLIP_IN_LOOP", raising=False)


@pytest.fixture
def fixer():
    return importlib.import_module("autoclip.fixer")


@pytest.fixture
def selfheal():
    return importlib.import_module("autoclip.selfheal")


@pytest.fixture
def fw(tmp_path, make_env):
    return FixWorld(tmp_path, make_env())


@pytest.fixture
def clean_env(monkeypatch):
    """Removes every variable this file talks about, so each test controls exactly what the parent process has."""
    for k in [*WINDOWS_VARS, *OLD_PASSED, *SECRETS, "AUTOCLIP_HOME"]:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


@pytest.fixture
def world(tmp_path, make_env, monkeypatch, fixer):
    """world() -> a FixWorld whose settings are also written to accounts.yaml (the CLI loads its own config from the
    home) and whose `fixer.run` runs the real fixer with the fake agent, the real-git runner and the fake tests."""

    def _make():
        fw = FixWorld(tmp_path, make_env())
        path = fw.env.home / "accounts.yaml"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["settings"] = {**(data.get("settings") or {}), **fw.cfg.settings}
        path.write_text(json.dumps(data), encoding="utf-8")
        probe = SimpleNamespace(agent=FakeAgent(AGENT_EDIT), tests=FakeTests(GREEN))
        real = fixer.run

        def wrapped(conn, cfg, **kw):
            kw.update(agent=probe.agent, git=fw.git, tests=probe.tests)
            return real(conn, cfg, **kw)

        monkeypatch.setattr(fixer, "run", wrapped)
        fw.probe = probe
        return fw

    return _make


def cli(env, capsys, *args):
    from autoclip import cli as climod

    try:
        code = climod.main(["--home", str(env.home), *args])
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr()
    return (0 if code is None else code), out.out, out.err


def run_watch_once(env, capsys, monkeypatch):
    from autoclip import cli_fixes

    monkeypatch.setattr(cli_fixes, "_sleep", lambda s: (_ for _ in ()).throw(KeyboardInterrupt))
    return cli(env, capsys, "fixes", "watch", "--once")


def real_fault_exc() -> BaseException:
    """A real code fault: a KeyError with its traceback."""
    return raised(lambda: {"clip": 1}["missing"])


def verdict_exc(text: str = INCIDENT) -> BaseException:
    return raised(_boom, text)


def _boom(text: str):
    raise RuntimeError(text)


def traceback_message(last_line: str) -> str:
    return ("Traceback (most recent call last):\n"
            '  File "autoclip/render.py", line 88, in render_clip\n'
            "    pick_clip(profile)\n"
            f"{last_line}")


def captured_verdict_sig(fw, text: str = INCIDENT, *, status: str = "muted", stage: str = "post",
                         lane: str = "post:instagram") -> str:
    """A verdict signature in the table as an older build would have left it (it was muted before verdicts were
    excluded): one real capture, then the status forced. Returns the signature."""
    from conftest import iso

    (res,) = capture_n(fw.conn, fw.cfg, 1, stage=stage, lane=lane, message=text, start=NOW)
    assert res is not None, "a verdict failure is still recorded"
    set_status(fw.conn, res.sig, status, muted_at=iso(NOW) if status in ("muted", "needs_owner") else None)
    return res.sig


def row_only_verdict_sig(fw, text: str = INCIDENT, *, status: str = "muted", sig: str = "ab12cd34ef56") -> str:
    """A verdict signature with no bundle at all, only the row: its stored error text is the normalized message."""
    from autoclip import selfheal
    from conftest import iso

    fw.conn.execute(
        "INSERT INTO fix_signatures(sig,stage,lane,error_type,error_norm,top_frame,classification,repo,status,count,"
        "cycle,first_seen,last_seen,muted_at,bundle_id,note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (sig, "post", "post:instagram", "Error", selfheal.normalize_message(text), "", "unknown", "autoclip", status,
         3, 1, iso(NOW), iso(NOW), iso(NOW), None, None))
    fw.conn.commit()
    return sig


# ---------------------------------------------------------------------------------------------------------
# 1. the agent environment
# ---------------------------------------------------------------------------------------------------------
def agent_env(fw, sig=None) -> dict:
    sig = sig or fw.mute()
    fw.run(sig)
    (call,) = fw.agent.calls
    return call["env"]


def set_windows_parent(monkeypatch):
    for k, v in {**OLD_PASSED, **WINDOWS_VARS}.items():
        monkeypatch.setenv(k, v)


def test_every_listed_windows_variable_present_in_the_parent_reaches_the_agent_with_its_value(fw, clean_env):
    set_windows_parent(clean_env)
    env = agent_env(fw)
    for k, v in WINDOWS_VARS.items():
        assert env.get(k) == v, f"{k} must reach the agent unchanged"


def test_the_variables_passed_before_still_pass(fw, clean_env):
    set_windows_parent(clean_env)
    env = agent_env(fw)
    for k, v in OLD_PASSED.items():
        assert env.get(k) == v, k


def test_the_agent_env_is_exactly_the_listed_names_plus_the_fixer_owned_ones(fw, clean_env):
    set_windows_parent(clean_env)
    for k, v in SECRETS.items():
        clean_env.setenv(k, v)
    env = agent_env(fw)
    allowed = set(OLD_PASSED) | set(WINDOWS_VARS) | {"AUTOCLIP_HOME"} | GIT_VARS
    assert set(env) <= allowed, sorted(set(env) - allowed)
    assert set(env) >= set(OLD_PASSED) | set(WINDOWS_VARS) | {"AUTOCLIP_HOME"}


@pytest.mark.parametrize("name", sorted(SECRETS))
def test_a_secret_or_unlisted_variable_never_reaches_the_agent(fw, clean_env, name):
    set_windows_parent(clean_env)
    clean_env.setenv(name, SECRETS[name])
    env = agent_env(fw)
    assert name not in env
    assert SECRETS[name] not in env.values()


def test_no_planted_secret_value_appears_anywhere_in_the_agent_env(fw, clean_env):
    set_windows_parent(clean_env)
    for k, v in SECRETS.items():
        clean_env.setenv(k, v)
    env = agent_env(fw)
    joined = "\n".join(f"{k}={v}" for k, v in env.items())
    for v in SECRETS.values():
        assert v not in joined


def test_a_listed_variable_the_parent_does_not_have_is_absent_not_empty(fw, clean_env):
    for k, v in OLD_PASSED.items():
        clean_env.setenv(k, v)
    clean_env.setenv("SystemRoot", WINDOWS_VARS["SystemRoot"])
    clean_env.setenv("ComSpec", WINDOWS_VARS["ComSpec"])
    env = agent_env(fw)
    assert env["SystemRoot"] == WINDOWS_VARS["SystemRoot"] and env["ComSpec"] == WINDOWS_VARS["ComSpec"]
    for k in set(WINDOWS_VARS) - {"SystemRoot", "ComSpec"}:
        assert k not in env, f"{k} is not in the parent, so it must not be invented"


def test_a_parent_with_no_windows_variables_gives_the_old_minimal_env(fw, clean_env):
    for k, v in OLD_PASSED.items():
        clean_env.setenv(k, v)
    env = agent_env(fw)
    assert set(env) <= set(OLD_PASSED) | {"AUTOCLIP_HOME"} | GIT_VARS
    assert not set(env) & set(WINDOWS_VARS)


def test_autoclip_home_is_an_empty_home_inside_the_work_dir_not_the_parents_home(fw, clean_env):
    set_windows_parent(clean_env)
    clean_env.setenv("AUTOCLIP_HOME", str(fw.env.home))
    sig = fw.mute()
    env = agent_env(fw, sig)
    inside = os.path.realpath(env["AUTOCLIP_HOME"])
    assert inside.startswith(os.path.realpath(str(fw.work_dir(sig))) + os.sep)
    assert os.path.realpath(env["AUTOCLIP_HOME"]) != os.path.realpath(str(fw.env.home))


def test_git_is_still_locked_down_for_the_agent_when_the_windows_variables_pass(fw, clean_env):
    set_windows_parent(clean_env)
    env = agent_env(fw)
    assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ALLOW_PROTOCOL"] == "none" and "GIT_CONFIG_GLOBAL" in env


def test_the_windows_variables_do_not_change_the_outcome_of_a_green_fix(fw, clean_env):
    set_windows_parent(clean_env)
    sig = fw.mute()
    (out,) = fw.run(sig)
    assert out.status == "ready"


# ---------------------------------------------------------------------------------------------------------
# 2a. self-heal: a content verdict is recorded but never mutes the lane
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", VERDICT_MESSAGES)
def test_a_verdict_repeated_many_times_never_mutes_the_lane(fw, selfheal, text):
    results = capture_n(fw.conn, fw.cfg, 8, stage="render", lane="render", message=text)
    assert all(r is not None for r in results), "every verdict failure is recorded"
    assert not any(r.muted for r in results)
    assert selfheal.lane_muted(fw.conn, "render", fw.cfg) is None
    assert selfheal.lane_muted(fw.conn, "render") is None
    row = sig_row(fw.conn, results[0].sig)
    assert row is not None and row["status"] not in selfheal.MUTING_STATUSES and row["status"] != "needs_owner"


def test_the_exact_incident_text_never_mutes_the_render_lane(fw, selfheal):
    results = capture_n(fw.conn, fw.cfg, 12, stage="render", lane="render", message=INCIDENT)
    assert {r.status for r in results}.isdisjoint(set(selfheal.MUTING_STATUSES))
    assert selfheal.lane_muted(fw.conn, "render") is None


def test_a_verdict_is_recorded_in_the_signature_table(fw):
    (res,) = capture_n(fw.conn, fw.cfg, 1, stage="render", lane="render", message=INCIDENT)
    row = sig_row(fw.conn, res.sig)
    assert row is not None and row["lane"] == "render" and row["count"] >= 1
    assert "no clip passed the profile rules" in row["error_norm"]


@pytest.mark.parametrize("text", [INCIDENT.upper(), INCIDENT.title(), VERDICT_MESSAGES[3].upper(),
                                  VERDICT_MESSAGES[4].replace("brief_violation", "Brief_Violation"),
                                  VERDICT_MESSAGES[5].replace("banned hashtag", "BANNED Hashtag")])
def test_the_verdict_match_ignores_case(fw, selfheal, text):
    results = capture_n(fw.conn, fw.cfg, 6, stage="render", lane="render", message=text)
    assert not any(r.muted for r in results)
    assert selfheal.lane_muted(fw.conn, "render") is None


def test_a_verdict_inside_a_longer_traceback_text_still_counts_as_a_verdict(fw, selfheal):
    text = traceback_message("RuntimeError: " + INCIDENT)
    results = capture_n(fw.conn, fw.cfg, 6, stage="render", lane="render", message=text)
    assert not any(r.muted for r in results)
    assert selfheal.lane_muted(fw.conn, "render") is None


def test_a_verdict_raised_as_an_exception_never_mutes_the_lane(fw, selfheal):
    exc = verdict_exc()
    results = capture_n(fw.conn, fw.cfg, 6, stage="render", lane="render", exc=exc)
    assert all(r is not None for r in results)
    assert not any(r.muted for r in results)
    assert selfheal.lane_muted(fw.conn, "render") is None


def test_a_repeated_verdict_never_tells_the_owner_the_lane_stopped(fw):
    capture_n(fw.conn, fw.cfg, 8, stage="render", lane="render", message=INCIDENT)
    assert "stopped after" not in needs_you_text(fw.cfg) + all_log_text(fw.cfg)
    assert "fixes run --sig" not in needs_you_text(fw.cfg)


def test_a_verdict_does_not_mute_the_lane_even_after_a_real_fault_failed_twice(fw, selfheal):
    capture_n(fw.conn, fw.cfg, 2, stage="render", lane="render", message="publikclip failed: exit 1")
    capture_n(fw.conn, fw.cfg, 10, stage="render", lane="render", message=INCIDENT)
    assert selfheal.lane_muted(fw.conn, "render") is None


def test_control_a_real_fault_message_still_mutes_after_three_identical_failures(fw, selfheal):
    results = capture_n(fw.conn, fw.cfg, 3, stage="render", lane="render", message="publikclip failed: exit 1")
    assert [r.status for r in results][-1] == "muted" and results[-1].muted
    assert selfheal.lane_muted(fw.conn, "render") == results[0].sig


def test_control_a_real_keyerror_traceback_still_mutes_after_three(fw, selfheal):
    results = capture_n(fw.conn, fw.cfg, 3, stage="render", lane="render", exc=real_fault_exc())
    assert results[-1].status == "muted"
    assert selfheal.lane_muted(fw.conn, "render") == results[0].sig


def test_control_a_keyerror_traceback_text_still_mutes_after_three(fw, selfheal):
    text = traceback_message("KeyError: 'clip'")
    results = capture_n(fw.conn, fw.cfg, 3, stage="render", lane="render", message=text)
    assert results[-1].status == "muted"
    assert selfheal.lane_muted(fw.conn, "render") == results[0].sig


def test_control_two_real_faults_do_not_mute_yet(fw, selfheal):
    results = capture_n(fw.conn, fw.cfg, 2, stage="render", lane="render", message="publikclip failed: exit 1")
    assert not any(r.muted for r in results)
    assert selfheal.lane_muted(fw.conn, "render") is None


def test_a_real_fault_still_mutes_a_lane_that_also_sees_verdicts(fw, selfheal):
    capture_n(fw.conn, fw.cfg, 5, stage="render", lane="render", message=INCIDENT)
    real = capture_n(fw.conn, fw.cfg, 3, stage="render", lane="render", message="publikclip failed: exit 1",
                     start=NOW + timedelta(hours=1))
    assert real[-1].status == "muted"
    assert selfheal.lane_muted(fw.conn, "render") == real[0].sig


# ---------------------------------------------------------------------------------------------------------
# 2b. the fixer never picks a verdict signature
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", VERDICT_MESSAGES)
def test_watch_once_attempts_nothing_for_a_muted_verdict_signature(world, capsys, monkeypatch, text):
    fw = world()
    sig = captured_verdict_sig(fw, text)
    code, out, err = run_watch_once(fw.env, capsys, monkeypatch)
    assert code == 0
    assert fw.attempts(sig) == [] and fw.probe.agent.calls == []
    assert "no candidates" in out
    assert sig_row(fw.conn, sig)["status"] == "muted"


@pytest.mark.parametrize("status", ["muted", "fix_failed"])
def test_a_verdict_signature_with_no_bundle_is_not_picked_either(world, capsys, monkeypatch, status):
    fw = world()
    sig = row_only_verdict_sig(fw, status=status)
    code, out, _ = run_watch_once(fw.env, capsys, monkeypatch)
    assert code == 0 and "no candidates" in out
    assert fw.attempts(sig) == [] and fw.probe.agent.calls == []


def test_fixer_run_without_a_sig_skips_a_verdict_and_fixes_the_real_fault(fw):
    verdict = captured_verdict_sig(fw)
    real = fw.mute(message="could not find the Share button on the inbox", start=NOW + timedelta(hours=1))
    outs = fw.run()
    assert [o.sig for o in outs] == [real]
    assert outs[0].status == "ready"
    assert fw.attempts(verdict) == [] and sig_row(fw.conn, verdict)["status"] == "muted"


def test_a_verdict_does_not_use_up_the_batch_limit_ahead_of_real_faults(fw):
    for i in range(4):  # older than the real fault, so a plain age order would pick them first
        captured_verdict_sig(fw, INCIDENT.replace("clip 0", f"clip {i}x").replace("originality_two_layer_share",
                                                                                 f"originality_kind{'abcd'[i]}"))
    real = fw.mute(message="could not find the Share button on the inbox", start=NOW + timedelta(hours=3))
    outs = fw.run(limit=1)
    assert [o.sig for o in outs] == [real]


def test_control_watch_once_still_picks_a_real_fault_signature(world, capsys, monkeypatch):
    fw = world()
    sig = fw.mute(message="could not find the Share button on the inbox")
    code, out, _ = run_watch_once(fw.env, capsys, monkeypatch)
    assert code == 0 and sig in out and "no candidates" not in out
    assert len(fw.attempts(sig)) == 1 and sig_row(fw.conn, sig)["status"] == "ready"


def test_control_watch_once_still_picks_a_real_exception_fault(world, capsys, monkeypatch):
    fw = world()
    sig = fw.mute()
    code, out, _ = run_watch_once(fw.env, capsys, monkeypatch)
    assert code == 0 and sig in out
    assert len(fw.attempts(sig)) == 1


def test_watch_with_a_verdict_and_a_real_fault_only_works_on_the_real_one(world, capsys, monkeypatch):
    fw = world()
    verdict = captured_verdict_sig(fw)
    real = fw.mute(message="could not find the Share button on the inbox", start=NOW + timedelta(hours=1))
    code, out, _ = run_watch_once(fw.env, capsys, monkeypatch)
    assert code == 0 and real in out and verdict not in out
    assert fw.attempts(verdict) == [] and len(fw.attempts(real)) == 1


# ---------------------------------------------------------------------------------------------------------
# 2c. fixes run --sig <verdict sig>
# ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("status", ["muted", "fix_failed", "needs_owner"])
def test_fixes_run_for_a_verdict_signature_says_so_and_exits_two(world, capsys, status):
    fw = world()
    sig = captured_verdict_sig(fw, status=status)
    code, out, err = cli(fw.env, capsys, "fixes", "run", "--sig", sig)
    assert code == 2
    assert f"sig {sig} is a content verdict, not a code fault; not attempted" in out + err
    assert "no candidates" not in out


def test_fixes_run_for_a_verdict_signature_starts_no_agent_and_changes_nothing(world, capsys):
    fw = world()
    sig = captured_verdict_sig(fw)
    before = dict(sig_row(fw.conn, sig))
    code, _, _ = cli(fw.env, capsys, "fixes", "run", "--sig", sig)
    assert code == 2
    assert fw.probe.agent.calls == [] and fw.probe.tests.calls == []
    assert fw.attempts(sig) == []
    assert sig_row(fw.conn, sig) == before
    assert not (fw.env.home / "fixes" / "work" / sig).exists()


def test_fixes_run_for_a_verdict_signature_with_no_bundle_also_exits_two(world, capsys):
    fw = world()
    sig = row_only_verdict_sig(fw)
    code, out, err = cli(fw.env, capsys, "fixes", "run", "--sig", sig)
    assert code == 2
    assert f"sig {sig} is a content verdict, not a code fault; not attempted" in out + err
    assert fw.probe.agent.calls == []


def test_the_verdict_refusal_text_has_no_em_dash(world, capsys):
    fw = world()
    sig = captured_verdict_sig(fw)
    _, out, err = cli(fw.env, capsys, "fixes", "run", "--sig", sig)
    assert EM_DASH not in out + err


def test_control_fixes_run_for_a_real_fault_signature_still_runs(world, capsys):
    fw = world()
    sig = fw.mute(message="could not find the Share button on the inbox")
    code, out, err = cli(fw.env, capsys, "fixes", "run", "--sig", sig)
    assert code == 0, err
    assert "content verdict" not in out + err
    assert f"{sig} ready" in out
    assert len(fw.probe.agent.calls) == 1
