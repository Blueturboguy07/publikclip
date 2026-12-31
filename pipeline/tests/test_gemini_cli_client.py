import fnmatch
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

from publikclip_pipeline.scoring import llm

SIMPLE_SCHEMA = {"type": "object", "required": ["ok"]}


@pytest.fixture(autouse=True)
def _reset_missing_models():
    llm.GeminiCliClient._missing.clear()
    yield
    llm.GeminiCliClient._missing.clear()


def _clear_google_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith("GOOGLE_") or key in {"PUBLIKCLIP_GEMINI_KEY_DIR", "PUBLIKCLIP_GEMINI_CLI_MODEL"}:
            monkeypatch.delenv(key, raising=False)


def _make_client(monkeypatch, tmp_path, bin_path="fake-gemini"):
    _clear_google_env(monkeypatch)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: bin_path)
    return llm.GeminiCliClient()


def _flag_values(cmd, *names):
    values = []
    i = 0
    while i < len(cmd):
        token = str(cmd[i])
        matched = False
        for name in names:
            if token == name:
                if i + 1 < len(cmd):
                    values.append(str(cmd[i + 1]))
                i += 2
                matched = True
                break
            if token.startswith(f"{name}="):
                values.append(token.split("=", 1)[1])
                i += 1
                matched = True
                break
        if not matched:
            i += 1
    return values


def _flag_value(cmd, *names):
    vals = _flag_values(cmd, *names)
    return vals[-1] if vals else None


def _rule_matches(rule, tool_name):
    pattern = rule.get("toolName")
    if isinstance(pattern, list):
        patterns = pattern
    else:
        patterns = [pattern]
    for pat in patterns:
        if not isinstance(pat, str):
            continue
        if pat == "*" or pat == tool_name or fnmatch.fnmatchcase(tool_name, pat):
            return True
    return False


def _evaluate_policy(policy_data, tool_name):
    rules = policy_data.get("rule")
    assert isinstance(rules, list) and rules, "policy TOML must define [[rule]] entries"
    matched = [r for r in rules if isinstance(r, dict) and _rule_matches(r, tool_name)]
    if not matched:
        return "no_match"
    top_priority = max(int(r.get("priority", 0)) for r in matched)
    winners = [r for r in matched if int(r.get("priority", 0)) == top_priority]
    decisions = {str(r.get("decision", "")).lower() for r in winners}
    if len(decisions) != 1:
        return "ambiguous"
    return next(iter(decisions))


def _ok_proc(cmd, response_text):
    return subprocess.CompletedProcess(cmd, 0, json.dumps({"response": response_text}), "")


def _write_key_folder(folder, *, project_id="example-proj-01", private_key="SYNTH_KEY_MATERIAL_001",
                      cap_usd=20.0, spent_usd=2.0, bom=False):
    folder.mkdir(parents=True, exist_ok=True)
    prefix = "\ufeff" if bom else ""
    sa_obj = {"private_key": private_key}
    if project_id is not None:
        sa_obj["project_id"] = project_id
    sa = folder / "gemini-sa.json"
    sa.write_text(prefix + json.dumps(sa_obj), encoding="utf-8")
    (folder / "gemini_config.json").write_text(prefix + json.dumps({"cap_usd": cap_usd}), encoding="utf-8")
    (folder / "gemini_spend.json").write_text(prefix + json.dumps({"usd": spent_usd}), encoding="utf-8")
    return sa


# 1. Read-only admin policy, no yolo or auto_edit.


def test_cli_is_read_only_with_admin_policy_and_no_yolo(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        assert "-y" not in cmd
        assert "--yolo" not in cmd
        assert not any(str(a).startswith("--yolo=") for a in cmd)
        approval_modes = _flag_values(cmd, "--approval-mode")
        for mode in approval_modes:
            assert mode.lower() not in {"yolo", "auto_edit"}
        policy_arg = _flag_value(cmd, "--admin-policy")
        assert policy_arg, "--admin-policy must be passed"
        policy_path = Path(policy_arg)
        assert policy_path.is_file(), "policy file must exist while CLI runs"
        captured["policy"] = tomllib.loads(policy_path.read_text(encoding="utf-8"))
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("check policy", SIMPLE_SCHEMA) == {"ok": True}

    policy = captured["policy"]
    assert _evaluate_policy(policy, "read_file") == "allow"
    for denied_tool in (
        "run_shell_command",
        "write_file",
        "replace",
        "web_fetch",
        "google_web_search",
        "list_directory",
        "mcp_fetch",
        "mcp_github_create_issue",
        "mcp_shell_exec",
        "delete_file",
        "mcp_custom",
    ):
        assert _evaluate_policy(policy, denied_tool) == "deny", f"{denied_tool} must be denied"


# 2. No user MCP servers or extensions.


def test_cli_disables_mcp_servers_and_extensions(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    seen_cmd = []

    def fake_run(cmd, **kwargs):
        seen_cmd[:] = list(cmd)
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("check isolation", SIMPLE_SCHEMA) == {"ok": True}

    assert _flag_value(seen_cmd, "--allowed-mcp-server-names") == "none"
    assert _flag_value(seen_cmd, "-e", "--extensions") == "none"


# 3. Temp working folder with only frames and policy, cleaned up afterwards.


def test_temp_working_folder_has_only_frames_and_policy_and_cleans_up(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    frames = [
        b"\xff\xd8\xffframe-one\x00\x01\x02",
        b"\xff\xd8\xffframe-two\x03\x04\x05",
        b"\xff\xd8\xffframe-three\x06\x07\x08",
    ]
    recorded = {}

    def fake_run(cmd, **kwargs):
        cwd = Path(kwargs["cwd"])
        assert cwd.is_dir()
        assert cwd.resolve() != Path.cwd().resolve()

        policy_path = Path(_flag_value(cmd, "--admin-policy")).resolve()
        assert policy_path.parent == cwd.resolve()

        gemini_dir = (cwd / ".gemini").resolve()
        entries = sorted(p.resolve() for p in cwd.iterdir())
        assert gemini_dir in entries and gemini_dir.is_dir()
        assert [p.name for p in gemini_dir.iterdir()] == ["settings.json"]
        assert (gemini_dir / "settings.json").is_file()
        file_entries = [p for p in entries if p != gemini_dir]
        assert all(p.is_file() for p in file_entries)
        frame_files = [p for p in file_entries if p != policy_path]
        assert len(frame_files) == len(frames)

        stdin_text = kwargs["input"]
        positions = []
        for fp in frame_files:
            pos = stdin_text.find(str(fp))
            if pos < 0:
                pos = stdin_text.find(fp.name)
            assert pos >= 0, f"frame {fp.name} must be named in prompt"
            positions.append((pos, fp))

        ordered_in_prompt = [fp for _, fp in sorted(positions, key=lambda pair: pair[0])]
        assert [fp.read_bytes() for fp in ordered_in_prompt] == frames
        assert [fp.read_bytes() for fp in frame_files] == frames

        recorded["cwd"] = cwd
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("inspect frames", SIMPLE_SCHEMA, images=frames) == {"ok": True}
    assert not recorded["cwd"].exists()


def test_temp_working_folder_without_frames_and_cleanup_on_failure(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    seen_cwds = []

    def fake_run_ok(cmd, **kwargs):
        cwd = Path(kwargs["cwd"])
        policy_path = Path(_flag_value(cmd, "--admin-policy")).resolve()
        gemini_dir = (cwd / ".gemini").resolve()
        entries = sorted(p.resolve() for p in cwd.iterdir())
        assert set(entries) == {policy_path, gemini_dir}
        assert gemini_dir.is_dir()
        assert [p.name for p in gemini_dir.iterdir()] == ["settings.json"]
        assert (gemini_dir / "settings.json").is_file()
        seen_cwds.append(cwd)
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run_ok)
    assert client.generate_json("text only", SIMPLE_SCHEMA) == {"ok": True}
    assert len(seen_cwds) == 1
    assert not seen_cwds[0].exists()

    failed_cwds = []

    def fake_run_fail(cmd, **kwargs):
        cwd = Path(kwargs["cwd"])
        assert cwd.is_dir()
        failed_cwds.append(cwd)
        return subprocess.CompletedProcess(cmd, 1, "", "backend error")

    monkeypatch.setattr(llm, "_run_cli", fake_run_fail)
    with pytest.raises(llm.LlmError):
        client.generate_json("will fail", SIMPLE_SCHEMA, images=[b"\x01\x02\x03"])
    assert failed_cwds
    assert all(not d.exists() for d in failed_cwds)


# 4. Prompt passed on stdin, never as an argument.


def test_prompt_passed_on_stdin_never_as_cli_argument(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    marker = "UNIQUE_STDIN_MARKER_73915"
    prompt = f"Analyze clip --fake-flag {marker}\nLine two of prompt."
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["input"] = kwargs.get("input")
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    schema = {"type": "object", "required": ["ok"], "properties": {"UNIQUE_SCHEMA_FIELD_902": {"type": "string"}}}
    assert client.generate_json(prompt, schema) == {"ok": True}

    assert isinstance(captured["input"], str)
    assert marker in captured["input"]
    assert prompt in captured["input"]
    assert "UNIQUE_SCHEMA_FIELD_902" in captured["input"]
    for arg in captured["cmd"]:
        assert marker not in str(arg)
        assert "--fake-flag" not in str(arg)
        assert "UNIQUE_SCHEMA_FIELD_902" not in str(arg)
    p_vals = _flag_values(captured["cmd"], "-p", "--prompt")
    for val in p_vals:
        assert val == ""


# 5. Key folder gating, BOM handling, project validation, spend cap, user credentials, secret safety.


@pytest.mark.parametrize("key_dir_value", [None, "", "   "])
def test_key_dir_unset_or_empty_ignores_home_folder_and_adds_no_google_env(monkeypatch, tmp_path, key_dir_value):
    client = _make_client(monkeypatch, tmp_path)
    fake_home = tmp_path / "home"
    decoy_dir = fake_home / ".claude" / "vertex-holder"
    _write_key_folder(decoy_dir, project_id="decoy-proj", cap_usd=0.0, spent_usd=500.0)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setattr(llm.Path, "home", lambda: fake_home)
    if key_dir_value is None:
        monkeypatch.delenv("PUBLIKCLIP_GEMINI_KEY_DIR", raising=False)
    else:
        monkeypatch.setenv("PUBLIKCLIP_GEMINI_KEY_DIR", key_dir_value)

    env_direct = client._env()
    assert not any(k.startswith("GOOGLE_") for k in env_direct)

    seen_env = {}

    def fake_run(cmd, **kwargs):
        seen_env.update(kwargs["env"])
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("no key dir", SIMPLE_SCHEMA) == {"ok": True}
    assert not any(k.startswith("GOOGLE_") for k in seen_env)


@pytest.mark.parametrize("use_bom", [False, True])
def test_key_dir_set_loads_files_with_optional_bom_and_sets_google_env(monkeypatch, tmp_path, use_bom):
    client = _make_client(monkeypatch, tmp_path)
    key_dir = tmp_path / "vertex-keys"
    sa = _write_key_folder(
        key_dir,
        project_id="sample-proj-88",
        private_key="SYNTH_KEY_OK_104",
        cap_usd=25.0,
        spent_usd=3.5,
        bom=use_bom,
    )
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_KEY_DIR", str(key_dir))

    direct = client._env()
    assert direct["GOOGLE_APPLICATION_CREDENTIALS"] == str(sa)
    assert direct["GOOGLE_GENAI_USE_VERTEXAI"] == "true"
    assert direct["GOOGLE_CLOUD_PROJECT"] == "sample-proj-88"
    assert direct.get("GOOGLE_CLOUD_LOCATION")

    seen_env = {}

    def fake_run(cmd, **kwargs):
        seen_env.update(kwargs["env"])
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("with key dir", SIMPLE_SCHEMA) == {"ok": True}
    assert seen_env["GOOGLE_APPLICATION_CREDENTIALS"] == str(sa)
    assert seen_env["GOOGLE_GENAI_USE_VERTEXAI"] == "true"
    assert seen_env["GOOGLE_CLOUD_PROJECT"] == "sample-proj-88"
    assert seen_env.get("GOOGLE_CLOUD_LOCATION")


@pytest.mark.parametrize(
    "sa_text",
    [
        '{"private_key":"SYNTH_SECRET_BROKEN_91"}',
        '{"project_id":"","private_key":"SYNTH_SECRET_BROKEN_91"}',
        '{"project_id":null,"private_key":"SYNTH_SECRET_BROKEN_91"}',
        '{"private_key":"SYNTH_SECRET_BROKEN_91", broken json',
        '["SYNTH_SECRET_BROKEN_91"]',
        '\ufeff{"private_key":"SYNTH_SECRET_BROKEN_91"}',
    ],
)
def test_key_dir_missing_project_or_broken_sa_raises_without_leaking_key(monkeypatch, tmp_path, sa_text):
    client = _make_client(monkeypatch, tmp_path)
    key_dir = tmp_path / "broken-keys"
    key_dir.mkdir()
    (key_dir / "gemini-sa.json").write_text(sa_text, encoding="utf-8")
    (key_dir / "gemini_config.json").write_text('{"cap_usd":50}', encoding="utf-8")
    (key_dir / "gemini_spend.json").write_text('{"usd":1}', encoding="utf-8")
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_KEY_DIR", str(key_dir))

    with pytest.raises(llm.LlmError) as env_exc:
        client._env()
    assert "SYNTH_SECRET_BROKEN_91" not in str(env_exc.value)

    called = False

    def fake_run(cmd, **kwargs):
        nonlocal called
        called = True
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    with pytest.raises(llm.LlmError) as gen_exc:
        client.generate_json("should not run", SIMPLE_SCHEMA)
    assert not called
    assert "SYNTH_SECRET_BROKEN_91" not in str(gen_exc.value)


@pytest.mark.parametrize(
    ("cap_usd", "spent_usd", "use_bom"),
    [
        (10.0, 10.0, False),
        (10.0, 14.25, False),
        (5.0, 5.0, True),
        (5.0, 8.75, True),
    ],
)
def test_key_dir_spend_at_or_above_cap_raises_cap_usd_reached(monkeypatch, tmp_path, cap_usd, spent_usd, use_bom):
    client = _make_client(monkeypatch, tmp_path)
    key_dir = tmp_path / "capped-keys"
    _write_key_folder(
        key_dir,
        project_id="sample-proj-cap",
        private_key="SYNTH_SECRET_CAP_77",
        cap_usd=cap_usd,
        spent_usd=spent_usd,
        bom=use_bom,
    )
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_KEY_DIR", str(key_dir))

    with pytest.raises(llm.LlmError, match="cap_usd reached") as env_exc:
        client._env()
    assert "SYNTH_SECRET_CAP_77" not in str(env_exc.value)

    called = False

    def fake_run(cmd, **kwargs):
        nonlocal called
        called = True
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    with pytest.raises(llm.LlmError, match="cap_usd reached") as gen_exc:
        client.generate_json("over cap", SIMPLE_SCHEMA)
    assert not called
    assert "SYNTH_SECRET_CAP_77" not in str(gen_exc.value)


def test_existing_google_application_credentials_skips_key_dir(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    key_dir = tmp_path / "ignored-keys"
    key_dir.mkdir()
    (key_dir / "gemini-sa.json").write_text("not valid json at all", encoding="utf-8")
    (key_dir / "gemini_config.json").write_text('{"cap_usd":1}', encoding="utf-8")
    (key_dir / "gemini_spend.json").write_text('{"usd":999}', encoding="utf-8")

    user_creds = str(tmp_path / "user-provided-sa.json")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", user_creds)
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_KEY_DIR", str(key_dir))

    direct = client._env()
    assert direct["GOOGLE_APPLICATION_CREDENTIALS"] == user_creds
    assert "GOOGLE_GENAI_USE_VERTEXAI" not in direct
    assert "GOOGLE_CLOUD_PROJECT" not in direct
    assert "GOOGLE_CLOUD_LOCATION" not in direct

    seen_env = {}

    def fake_run(cmd, **kwargs):
        seen_env.update(kwargs["env"])
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("user creds win", SIMPLE_SCHEMA) == {"ok": True}
    assert seen_env["GOOGLE_APPLICATION_CREDENTIALS"] == user_creds
    assert "GOOGLE_CLOUD_PROJECT" not in seen_env


def test_subprocess_errors_never_leak_private_key(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    key_dir = tmp_path / "valid-keys"
    secret = "SYNTH_PRIVATE_KEY_NEVER_LEAK_5512"
    _write_key_folder(key_dir, project_id="sample-proj-err", private_key=secret)
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_KEY_DIR", str(key_dir))

    monkeypatch.setattr(
        llm,
        "_run_cli",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "API error: upstream denied"),
    )
    with pytest.raises(llm.LlmError) as exc:
        client.generate_json("fail with key dir", SIMPLE_SCHEMA)
    assert secret not in str(exc.value)

    def raise_timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kw["timeout"])

    monkeypatch.setattr(llm, "_run_cli", raise_timeout)
    with pytest.raises(llm.LlmError) as timeout_exc:
        client.generate_json("timeout with key dir", SIMPLE_SCHEMA)
    assert secret not in str(timeout_exc.value)


# 6. Error extraction and formatting.


@pytest.mark.parametrize("returncode", [1, 0])
def test_error_json_on_stdout_surfaces_error_message(monkeypatch, tmp_path, returncode):
    client = _make_client(monkeypatch, tmp_path)
    reason = "Requested entity could not be found in project"
    stdout = json.dumps({"error": {"message": reason}})
    monkeypatch.setattr(
        llm,
        "_run_cli",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, returncode, stdout, ""),
    )
    with pytest.raises(llm.LlmError) as exc:
        client.generate_json("json error", SIMPLE_SCHEMA)
    assert reason in str(exc.value)


def test_error_stderr_keeps_model_error_and_drops_warning_report_and_stack(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    stderr = "\n".join(
        [
            "Warning: 256-color support not detected, falling back to 16 colors",
            "Error when talking to Gemini API Full report available at: /x/y.json ModelNotFoundError: model-alpha-9 was not found",
            "    at foo (file:///usr/local/lib/gemini/index.js:42:11)",
            "    at bar (file:///usr/local/lib/gemini/run.js:18:5)",
        ]
    )
    monkeypatch.setattr(
        llm,
        "_run_cli",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", stderr),
    )
    with pytest.raises(llm.LlmError) as exc:
        client.generate_json("model missing", SIMPLE_SCHEMA)

    msg = str(exc.value)
    assert "ModelNotFoundError" in msg
    assert "model-alpha-9 was not found" in msg
    assert "256-color" not in msg
    assert "Warning:" not in msg
    assert "/x/y.json" not in msg
    assert "Full report available" not in msg
    assert "at foo" not in msg
    assert "file:///" not in msg


def test_error_stderr_skips_warning_and_stack_even_when_reason_is_plain(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)

    stderr_warn_keyword = "\n".join(
        [
            "Warning: 256-color terminfo not found, falling back to 16 colors",
            "Error when talking to Gemini API Full report available at: /x/y.json ModelNotFoundError: model-beta-2 was not found",
            "    at foo (file:///opt/cli/index.js:12:3)",
        ]
    )
    monkeypatch.setattr(
        llm,
        "_run_cli",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", stderr_warn_keyword),
    )
    with pytest.raises(llm.LlmError) as exc1:
        client.generate_json("warn keyword", SIMPLE_SCHEMA)
    msg1 = str(exc1.value)
    assert "ModelNotFoundError" in msg1
    assert "terminfo" not in msg1
    assert "Warning:" not in msg1

    stderr_plain_reason = "\n".join(
        [
            "Warning: 256-color support not detected",
            "    at foo (file:///opt/cli/index.js:12:3)",
            "Connection reset by peer",
        ]
    )
    monkeypatch.setattr(
        llm,
        "_run_cli",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", stderr_plain_reason),
    )
    with pytest.raises(llm.LlmError) as exc2:
        client.generate_json("plain reason", SIMPLE_SCHEMA)
    msg2 = str(exc2.value)
    assert "Connection reset by peer" in msg2
    assert "Warning:" not in msg2
    assert "at foo" not in msg2


def test_error_non_json_stdout_with_returncode_1(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)

    monkeypatch.setattr(
        llm,
        "_run_cli",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 1, "<html>502 Bad Gateway</html>", "Upstream service unavailable"
        ),
    )
    with pytest.raises(llm.LlmError) as exc:
        client.generate_json("non json with stderr", SIMPLE_SCHEMA)
    msg = str(exc.value)
    assert "Upstream service unavailable" in msg
    assert "Expecting value" not in msg

    monkeypatch.setattr(
        llm,
        "_run_cli",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "not valid json", ""),
    )
    with pytest.raises(llm.LlmError) as exc2:
        client.generate_json("non json without stderr", SIMPLE_SCHEMA)
    msg2 = str(exc2.value)
    assert "Expecting value" not in msg2
    assert len(msg2.split()) >= 3


def test_error_timeout_reports_seconds_without_command_or_prompt(monkeypatch, tmp_path):
    bin_path = "/opt/fake/bin/unique-gemini-binary"
    client = _make_client(monkeypatch, tmp_path, bin_path=bin_path)
    monkeypatch.setattr(llm, "GEMINI_CLI_TIMEOUT", 47.0)
    prompt_secret = "TIMEOUT_PROMPT_SECRET_6204"

    def raise_timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kw["timeout"], output="partial")

    monkeypatch.setattr(llm, "_run_cli", raise_timeout)
    with pytest.raises(llm.LlmError) as exc:
        client.generate_json(f"Score {prompt_secret}", SIMPLE_SCHEMA)

    msg = str(exc.value)
    assert re.search(r"\b47\s+seconds?\b", msg)
    assert bin_path not in msg
    assert "--admin-policy" not in msg
    assert prompt_secret not in msg


def test_error_old_cli_unknown_admin_policy_tells_user_to_update(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    monkeypatch.setattr(
        llm,
        "_run_cli",
        lambda cmd, **kw: subprocess.CompletedProcess(
            cmd, 1, "", "Unknown arguments: admin-policy, adminPolicy\n"
        ),
    )
    with pytest.raises(llm.LlmError) as exc:
        client.generate_json("old cli", SIMPLE_SCHEMA)
    msg = str(exc.value)
    assert re.search(r"\b(update|upgrade)\b", msg, re.I)


def test_error_empty_output_still_gives_a_sentence(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    monkeypatch.setattr(
        llm,
        "_run_cli",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", ""),
    )
    with pytest.raises(llm.LlmError) as exc:
        client.generate_json("empty failure", SIMPLE_SCHEMA)
    msg = str(exc.value).strip()
    assert not msg.endswith(":")
    body = msg.split(":", 1)[1].strip() if ":" in msg else msg
    segments = [seg.strip() for seg in body.split(";") if seg.strip()]
    assert segments
    for seg in segments:
        reason = seg.split(":", 1)[1].strip() if ":" in seg else seg
        assert len(reason.split()) >= 2, f"expected sentence in segment: {seg}"


# 7. Prose/fences parsing, fallback model, disk cache, schema retry.


@pytest.mark.parametrize(
    "response_text",
    [
        'Sure, here is the result: {"ok": true, "score": 7}. Done.',
        'Summary below:\n```json\n{"ok": true, "score": 7}\n```\nThanks.',
        '```\n{"ok": true, "score": 7}\n```',
    ],
)
def test_parses_json_wrapped_in_prose_or_fences(monkeypatch, tmp_path, response_text):
    client = _make_client(monkeypatch, tmp_path)
    monkeypatch.setattr(llm, "_run_cli", lambda cmd, **kw: _ok_proc(cmd, response_text))
    schema = {"type": "object", "required": ["ok", "score"]}
    assert client.generate_json("wrapped json", schema) == {"ok": True, "score": 7}


def test_falls_back_to_second_model_after_first_fails_twice(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    models_seen = []

    def fake_run(cmd, **kw):
        model = _flag_value(cmd, "-m", "--model")
        models_seen.append(model)
        if len(models_seen) <= 2:
            return subprocess.CompletedProcess(cmd, 1, "", "Model overloaded error")
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("try fallback", SIMPLE_SCHEMA) == {"ok": True}
    assert len(models_seen) == 3
    assert models_seen[0] == models_seen[1]
    assert models_seen[2] != models_seen[0]


def test_disk_cache_skips_cli_on_second_call(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return _ok_proc(cmd, '{"ok": true, "n": 42}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    schema = {"type": "object", "required": ["ok", "n"]}
    frames = [b"\xff\xd8\xffcached-frame"]

    first = client.generate_json("same prompt", schema, images=frames)
    second = llm.GeminiCliClient().generate_json("same prompt", schema, images=frames)

    assert first == {"ok": True, "n": 42}
    assert second == first
    assert len(calls) == 1


@pytest.mark.parametrize(
    "bad_response",
    [
        '{"ok": true}',
        "[1, 2, 3]",
    ],
)
def test_schema_mismatch_is_retried(monkeypatch, tmp_path, bad_response):
    client = _make_client(monkeypatch, tmp_path)
    schema = {"type": "object", "required": ["ok", "score"]}
    calls = 0

    def fake_run(cmd, **kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _ok_proc(cmd, bad_response)
        return _ok_proc(cmd, '{"ok": true, "score": 9}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("needs score", schema) == {"ok": True, "score": 9}
    assert calls == 2


def test_persistent_schema_mismatch_raises_and_does_not_cache(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    schema = {"type": "object", "required": ["ok", "score"]}
    calls = 0

    def fake_run(cmd, **kw):
        nonlocal calls
        calls += 1
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    with pytest.raises(llm.LlmError):
        client.generate_json("always missing score", schema)
    assert calls >= 2
    assert list((tmp_path / "cache").iterdir()) == []
# 8. PUBLIKCLIP_GEMINI_CLI_MODEL chooses the first model; empty or unset uses default.


@pytest.mark.parametrize("env_value", ["custom-first-model", "  custom-first-model  "])
def test_env_model_override_chooses_first_model_and_falls_back(monkeypatch, tmp_path, env_value):
    _clear_google_env(monkeypatch)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: "fake-gemini")
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_CLI_MODEL", env_value)

    client = llm.GeminiCliClient()
    models_seen = []

    def fake_run(cmd, **kw):
        model = _flag_value(cmd, "-m", "--model")
        models_seen.append(model)
        if len(models_seen) <= 2:
            return subprocess.CompletedProcess(cmd, 1, "", "Transient backend error")
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("override model", SIMPLE_SCHEMA) == {"ok": True}
    assert models_seen[:2] == ["custom-first-model", "custom-first-model"]
    assert len(models_seen) == 3
    assert models_seen[2] == llm.GEMINI_CLI_FALLBACK_MODEL
    assert models_seen[2] != "custom-first-model"


@pytest.mark.parametrize("env_value", [None, "", "   "])
def test_env_model_empty_or_unset_uses_default(monkeypatch, tmp_path, env_value):
    _clear_google_env(monkeypatch)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: "fake-gemini")
    if env_value is None:
        monkeypatch.delenv("PUBLIKCLIP_GEMINI_CLI_MODEL", raising=False)
    else:
        monkeypatch.setenv("PUBLIKCLIP_GEMINI_CLI_MODEL", env_value)

    client = llm.GeminiCliClient()
    models_seen = []

    def fake_run(cmd, **kw):
        models_seen.append(_flag_value(cmd, "-m", "--model"))
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("default model", SIMPLE_SCHEMA) == {"ok": True}
    assert models_seen == [llm.GEMINI_CLI_MODEL_LARGE]


# 9. Missing model is not retried, backup is asked at once, remembered across clients, all-missing still tries.


def test_missing_model_falls_back_immediately_and_new_clients_skip_it(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    primary = llm.GEMINI_CLI_MODEL_LARGE
    backup = llm.GEMINI_CLI_FALLBACK_MODEL
    assert primary != backup
    calls = []

    def fake_run(cmd, **kw):
        model = _flag_value(cmd, "-m", "--model")
        calls.append(model)
        if model == primary:
            stderr = (
                "Error when talking to Gemini API Full report available at: /x/y.json "
                f"ModelNotFoundError: Publisher model projects/sample/locations/global/publishers/google/models/{model} was not found\n"
                "    at run (file:///opt/cli/index.js:10:2)"
            )
            return subprocess.CompletedProcess(cmd, 1, "", stderr)
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)

    # First call: primary tried once (never retried), backup asked immediately.
    assert client.generate_json("call one", SIMPLE_SCHEMA) == {"ok": True}
    assert calls == [primary, backup]

    # Second call on the same client skips the missing model.
    calls.clear()
    assert client.generate_json("call two", SIMPLE_SCHEMA) == {"ok": True}
    assert calls == [backup]

    # A brand new client in the same process also skips the missing model.
    calls.clear()
    fresh_client = llm.GeminiCliClient()
    assert fresh_client.generate_json("call three", SIMPLE_SCHEMA) == {"ok": True}
    assert calls == [backup]


def test_all_models_missing_later_call_still_tries_and_raises_clear_error(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    primary = llm.GEMINI_CLI_MODEL_LARGE
    backup = llm.GEMINI_CLI_FALLBACK_MODEL
    calls = []

    def fake_run(cmd, **kw):
        model = _flag_value(cmd, "-m", "--model")
        calls.append(model)
        stderr = (
            f"ModelNotFoundError: Publisher model projects/sample/locations/global/publishers/google/models/{model} was not found"
        )
        return subprocess.CompletedProcess(cmd, 1, "", stderr)

    monkeypatch.setattr(llm, "_run_cli", fake_run)

    with pytest.raises(llm.LlmError) as first_exc:
        client.generate_json("first all missing", SIMPLE_SCHEMA)
    assert calls == [primary, backup]
    assert primary in str(first_exc.value)
    assert backup in str(first_exc.value)
    assert "not found" in str(first_exc.value).lower()

    # Later call (from a new client) when every model is already marked missing must still try and raise clearly.
    calls.clear()
    later_client = llm.GeminiCliClient()
    with pytest.raises(llm.LlmError) as second_exc:
        later_client.generate_json("second all missing", SIMPLE_SCHEMA)
    assert calls == [primary, backup]
    assert primary in str(second_exc.value)
    assert backup in str(second_exc.value)
    assert "not found" in str(second_exc.value).lower()


def test_missing_model_memory_is_clean_after_previous_test(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    models_seen = []

    def fake_run(cmd, **kw):
        models_seen.append(_flag_value(cmd, "-m", "--model"))
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("fresh test starts clean", SIMPLE_SCHEMA) == {"ok": True}
    assert models_seen == [llm.GEMINI_CLI_MODEL_LARGE]


# 10. When every model fails, the error names each model with its own reason.


def test_all_models_fail_reports_each_model_with_its_own_reason(monkeypatch, tmp_path):
    _clear_google_env(monkeypatch)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: "fake-gemini")
    monkeypatch.setattr(llm, "GEMINI_CLI_TIMEOUT", 47.0)
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_CLI_MODEL", "first-model-alpha")

    client = llm.GeminiCliClient()
    backup = llm.GEMINI_CLI_FALLBACK_MODEL

    def fake_run_timeout_then_quota(cmd, **kw):
        model = _flag_value(cmd, "-m", "--model")
        if model == "first-model-alpha":
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kw["timeout"])
        return subprocess.CompletedProcess(cmd, 1, "", "Quota limit exceeded on backup")

    monkeypatch.setattr(llm, "_run_cli", fake_run_timeout_then_quota)
    with pytest.raises(llm.LlmError) as exc:
        client.generate_json("timeout then quota", SIMPLE_SCHEMA)

    msg = str(exc.value)
    parts = [part.strip() for part in msg.split(";")]
    first_parts = [p for p in parts if "first-model-alpha" in p]
    backup_parts = [p for p in parts if backup in p]
    assert first_parts, f"first model missing from error: {msg}"
    assert backup_parts, f"backup model missing from error: {msg}"
    assert re.search(r"\b47\s+seconds?\b", first_parts[0])
    assert "Quota limit exceeded on backup" in backup_parts[0]

    # Also verify distinct non-timeout errors (missing first model + overloaded backup) both stay visible.
    llm.GeminiCliClient._missing.clear()

    def fake_run_missing_then_overloaded(cmd, **kw):
        model = _flag_value(cmd, "-m", "--model")
        if model == "first-model-alpha":
            return subprocess.CompletedProcess(
                cmd, 1, "", f"ModelNotFoundError: Publisher model {model} was not found"
            )
        return subprocess.CompletedProcess(cmd, 1, "", "Service overloaded error")

    monkeypatch.setattr(llm, "_run_cli", fake_run_missing_then_overloaded)
    with pytest.raises(llm.LlmError) as exc2:
        client.generate_json("missing then overloaded", SIMPLE_SCHEMA)

    msg2 = str(exc2.value)
    parts2 = [part.strip() for part in msg2.split(";")]
    first_parts2 = [p for p in parts2 if "first-model-alpha" in p]
    backup_parts2 = [p for p in parts2 if backup in p]
    assert first_parts2 and "not found" in first_parts2[0].lower()
    assert backup_parts2 and "Service overloaded error" in backup_parts2[0]
# Extra coverage across points 1-10 and thorough disk cache isolation (point 7).


def test_temp_working_folder_cleans_up_on_timeout_and_keeps_11_frames_in_order(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    frames = [f"\xff\xd8\xffframe-{i:02d}-payload".encode("latin1") for i in range(1, 12)]
    seen = {}

    def fake_run_ok(cmd, **kwargs):
        cwd = Path(kwargs["cwd"])
        policy_path = Path(_flag_value(cmd, "--admin-policy")).resolve()
        gemini_dir = (cwd / ".gemini").resolve()
        entries = sorted(p.resolve() for p in cwd.iterdir())
        assert gemini_dir in entries and gemini_dir.is_dir()
        assert [p.name for p in gemini_dir.iterdir()] == ["settings.json"]
        assert (gemini_dir / "settings.json").is_file()
        frame_files = [p for p in entries if p not in {policy_path, gemini_dir}]
        assert all(p.is_file() for p in frame_files)
        assert len(frame_files) == 11
        stdin_text = kwargs["input"]
        positions = [stdin_text.index(str(cwd / fp.name)) for fp in frame_files]
        assert positions == sorted(positions), "frames must be named in order in the prompt"
        assert [fp.read_bytes() for fp in frame_files] == frames
        seen["ok_cwd"] = cwd
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run_ok)
    assert client.generate_json("eleven frames", SIMPLE_SCHEMA, images=frames) == {"ok": True}
    assert not seen["ok_cwd"].exists()

    timeout_cwds = []

    def fake_run_timeout(cmd, **kwargs):
        cwd = Path(kwargs["cwd"])
        assert cwd.is_dir()
        timeout_cwds.append(cwd)
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(llm, "_run_cli", fake_run_timeout)
    with pytest.raises(llm.LlmError):
        client.generate_json("timeout cleanup", SIMPLE_SCHEMA, images=frames[:2])
    assert timeout_cwds
    assert all(not d.exists() for d in timeout_cwds)


def test_key_dir_without_sa_file_adds_no_google_env(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    key_dir = tmp_path / "empty-key-dir"
    key_dir.mkdir()
    (key_dir / "gemini_config.json").write_text('{"cap_usd":1}', encoding="utf-8")
    (key_dir / "gemini_spend.json").write_text('{"usd":999}', encoding="utf-8")
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_KEY_DIR", str(key_dir))

    env = client._env()
    assert not any(k.startswith("GOOGLE_") for k in env)


@pytest.mark.parametrize("bom_target", ["sa", "config", "spend"])
def test_key_dir_handles_bom_on_each_json_file_individually(monkeypatch, tmp_path, bom_target):
    client = _make_client(monkeypatch, tmp_path)
    key_dir = tmp_path / f"bom-{bom_target}"
    key_dir.mkdir()

    def write_json(name, payload, with_bom):
        prefix = "\ufeff" if with_bom else ""
        (key_dir / name).write_text(prefix + json.dumps(payload), encoding="utf-8")

    write_json("gemini-sa.json", {"project_id": f"proj-{bom_target}", "private_key": "SYNTH_BOM_KEY_99"}, bom_target == "sa")
    if bom_target == "sa":
        write_json("gemini_config.json", {"cap_usd": 10.0}, False)
        write_json("gemini_spend.json", {"usd": 2.0}, False)
        monkeypatch.setenv("PUBLIKCLIP_GEMINI_KEY_DIR", str(key_dir))
        env = client._env()
        assert env["GOOGLE_CLOUD_PROJECT"] == "proj-sa"
        assert env["GOOGLE_GENAI_USE_VERTEXAI"] == "true"
        assert env.get("GOOGLE_CLOUD_LOCATION")
    else:
        write_json("gemini_config.json", {"cap_usd": 5.0}, bom_target == "config")
        write_json("gemini_spend.json", {"usd": 5.0}, bom_target == "spend")
        monkeypatch.setenv("PUBLIKCLIP_GEMINI_KEY_DIR", str(key_dir))
        with pytest.raises(llm.LlmError, match="cap_usd reached") as exc:
            client._env()
        assert "SYNTH_BOM_KEY_99" not in str(exc.value)


def test_error_stderr_skips_startup_notes_and_prefers_json_error(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    stderr = "\n".join(
        [
            "[STARTUP] Recording metric error counter initialized",
            "(node:4321) Warning: ExperimentalWarning: something",
            "Quota exhausted for this project",
            "    at callApi (file:///opt/cli/api.js:99:7)",
        ]
    )
    monkeypatch.setattr(
        llm,
        "_run_cli",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", stderr),
    )
    with pytest.raises(llm.LlmError) as exc1:
        client.generate_json("startup noise", SIMPLE_SCHEMA)
    msg1 = str(exc1.value)
    assert "Quota exhausted for this project" in msg1
    assert "[STARTUP]" not in msg1
    assert "ExperimentalWarning" not in msg1
    assert "callApi" not in msg1

    stdout_err = json.dumps({"error": {"message": "Direct JSON API failure"}})
    monkeypatch.setattr(
        llm,
        "_run_cli",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout_err, stderr),
    )
    with pytest.raises(llm.LlmError) as exc2:
        client.generate_json("json over stderr", SIMPLE_SCHEMA)
    msg2 = str(exc2.value)
    assert "Direct JSON API failure" in msg2
    assert "Quota exhausted for this project" not in msg2


def test_disk_cache_reused_by_new_client_in_new_run(monkeypatch, tmp_path):
    _clear_google_env(monkeypatch)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: "fake-gemini")
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_CLI_MODEL", "model-run-a")

    schema = {"type": "object", "required": ["ok", "tag"]}
    frames = [b"\xff\xd8\xffimg-a", b"\xff\xd8\xffimg-b"]
    calls = 0

    def fake_run(cmd, **kw):
        nonlocal calls
        calls += 1
        return _ok_proc(cmd, json.dumps({"ok": True, "tag": f"call-{calls}"}))

    monkeypatch.setattr(llm, "_run_cli", fake_run)

    first = llm.GeminiCliClient().generate_json("shared prompt", schema, images=frames)
    assert first == {"ok": True, "tag": "call-1"}
    assert calls == 1

    # Simulate a brand new run with fresh process memory and a new client instance.
    llm.GeminiCliClient._missing.clear()
    second = llm.GeminiCliClient().generate_json("shared prompt", schema, images=frames)
    assert second == {"ok": True, "tag": "call-1"}
    assert calls == 1


@pytest.mark.parametrize(
    "change",
    [
        "prompt",
        "schema",
        "first_model",
        "frame_bytes",
        "frame_count_fewer",
        "frame_count_more",
        "frame_count_empty",
        "frame_order",
    ],
)
def test_disk_cache_misses_on_each_single_difference(monkeypatch, tmp_path, change):
    _clear_google_env(monkeypatch)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: "fake-gemini")

    base_prompt = "score this clip"
    base_schema = {"type": "object", "required": ["ok", "tag"]}
    base_model = "first-model-base"
    f1 = b"\xff\xd8\xffframe-alpha-001"
    f2 = b"\xff\xd8\xffframe-beta-002"
    f3 = b"\xff\xd8\xffframe-gamma-003"
    base_frames = [f1, f2]

    calls = 0

    def fake_run(cmd, **kw):
        nonlocal calls
        calls += 1
        return _ok_proc(cmd, json.dumps({"ok": True, "tag": f"ans-{calls}"}))

    monkeypatch.setattr(llm, "_run_cli", fake_run)

    monkeypatch.setenv("PUBLIKCLIP_GEMINI_CLI_MODEL", base_model)
    base_ans = llm.GeminiCliClient().generate_json(base_prompt, base_schema, images=base_frames)
    assert base_ans == {"ok": True, "tag": "ans-1"}
    assert calls == 1

    alt_prompt = base_prompt
    alt_schema = base_schema
    alt_model = base_model
    alt_frames = list(base_frames)

    if change == "prompt":
        alt_prompt = "score this clip differently"
    elif change == "schema":
        alt_schema = {"type": "object", "required": ["ok", "tag"], "properties": {"tag": {"type": "string"}}}
    elif change == "first_model":
        alt_model = "first-model-other"
    elif change == "frame_bytes":
        alt_frames = [f1, b"\xff\xd8\xffframe-beta-009"]
    elif change == "frame_count_fewer":
        alt_frames = [f1]
    elif change == "frame_count_more":
        alt_frames = [f1, f2, f3]
    elif change == "frame_count_empty":
        alt_frames = []
    elif change == "frame_order":
        alt_frames = [f2, f1]

    monkeypatch.setenv("PUBLIKCLIP_GEMINI_CLI_MODEL", alt_model)
    alt_ans = llm.GeminiCliClient().generate_json(alt_prompt, alt_schema, images=alt_frames)
    assert alt_ans == {"ok": True, "tag": "ans-2"}
    assert calls == 2

    # Repeat the variant call: must now hit its own cache entry without starting the CLI.
    alt_repeat = llm.GeminiCliClient().generate_json(alt_prompt, alt_schema, images=alt_frames)
    assert alt_repeat == {"ok": True, "tag": "ans-2"}
    assert calls == 2

    # Repeat the original call: must still return the original cached answer without starting the CLI.
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_CLI_MODEL", base_model)
    base_repeat = llm.GeminiCliClient().generate_json(base_prompt, base_schema, images=base_frames)
    assert base_repeat == {"ok": True, "tag": "ans-1"}
    assert calls == 2


@pytest.mark.parametrize("first_failure_kind", ["transient", "missing"])
def test_disk_cache_reuses_backup_model_answer_for_same_call(monkeypatch, tmp_path, first_failure_kind):
    _clear_google_env(monkeypatch)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: "fake-gemini")
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_CLI_MODEL", "primary-model-cache")

    schema = {"type": "object", "required": ["ok", "source"]}
    frames = [b"\xff\xd8\xffbackup-frame"]
    calls = []

    def fake_run(cmd, **kw):
        model = _flag_value(cmd, "-m", "--model")
        calls.append(model)
        if model == "primary-model-cache":
            if first_failure_kind == "missing":
                return subprocess.CompletedProcess(
                    cmd, 1, "", f"ModelNotFoundError: Publisher model {model} was not found"
                )
            return subprocess.CompletedProcess(cmd, 1, "", "Primary overloaded error")
        return _ok_proc(cmd, json.dumps({"ok": True, "source": f"backup-{first_failure_kind}"}))

    monkeypatch.setattr(llm, "_run_cli", fake_run)

    first = llm.GeminiCliClient().generate_json("backup cache prompt", schema, images=frames)
    assert first == {"ok": True, "source": f"backup-{first_failure_kind}"}
    expected_calls = (
        ["primary-model-cache", llm.GEMINI_CLI_FALLBACK_MODEL]
        if first_failure_kind == "missing"
        else ["primary-model-cache", "primary-model-cache", llm.GEMINI_CLI_FALLBACK_MODEL]
    )
    assert calls == expected_calls

    # Same client and a new client in a simulated new run both reuse the backup answer without starting the CLI.
    calls.clear()
    second = llm.GeminiCliClient().generate_json("backup cache prompt", schema, images=frames)
    assert second == first
    assert calls == []

    llm.GeminiCliClient._missing.clear()
    third = llm.GeminiCliClient().generate_json("backup cache prompt", schema, images=frames)
    assert third == first
    assert calls == []


def test_failed_cli_call_is_not_cached_and_first_model_gets_two_tries(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    calls = []

    def fail_all(cmd, **kw):
        calls.append(_flag_value(cmd, "-m", "--model"))
        return subprocess.CompletedProcess(cmd, 1, "", "Upstream failure")

    monkeypatch.setattr(llm, "_run_cli", fail_all)
    with pytest.raises(llm.LlmError):
        client.generate_json("retryable prompt", SIMPLE_SCHEMA)
    assert list((tmp_path / "cache").iterdir()) == []
    assert len(calls) == 4

    # Now the first model fails once and succeeds on attempt 2: backup model is not needed.
    calls.clear()

    def succeed_on_second_try(cmd, **kw):
        calls.append(_flag_value(cmd, "-m", "--model"))
        if len(calls) == 1:
            return subprocess.CompletedProcess(cmd, 1, "", "Brief glitch error")
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", succeed_on_second_try)
    assert client.generate_json("retryable prompt", SIMPLE_SCHEMA) == {"ok": True}
    assert calls == [llm.GEMINI_CLI_MODEL_LARGE, llm.GEMINI_CLI_MODEL_LARGE]


def test_non_json_prose_response_is_retried(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    calls = 0

    def fake_run(cmd, **kw):
        nonlocal calls
        calls += 1
        if calls == 1:
            return _ok_proc(cmd, "I am unable to provide structured output right now.")
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("prose then json", SIMPLE_SCHEMA) == {"ok": True}
    assert calls == 2


def test_missing_model_in_json_stdout_skips_retry_and_is_remembered(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    primary = llm.GEMINI_CLI_MODEL_LARGE
    backup = llm.GEMINI_CLI_FALLBACK_MODEL
    calls = []

    def fake_run(cmd, **kw):
        model = _flag_value(cmd, "-m", "--model")
        calls.append(model)
        if model == primary:
            payload = {"error": {"message": f"ModelNotFoundError: Publisher model {model} was not found"}}
            return subprocess.CompletedProcess(cmd, 1, json.dumps(payload), "")
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("missing json 1", SIMPLE_SCHEMA) == {"ok": True}
    assert calls == [primary, backup]

    calls.clear()
    assert llm.GeminiCliClient().generate_json("missing json 2", SIMPLE_SCHEMA) == {"ok": True}
    assert calls == [backup]


def test_env_model_same_as_backup_is_not_tried_twice_as_two_models(monkeypatch, tmp_path):
    _clear_google_env(monkeypatch)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: "fake-gemini")
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_CLI_MODEL", llm.GEMINI_CLI_FALLBACK_MODEL)

    calls = []

    def fake_run(cmd, **kw):
        calls.append(_flag_value(cmd, "-m", "--model"))
        return subprocess.CompletedProcess(cmd, 1, "", "Backend error")

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    with pytest.raises(llm.LlmError):
        llm.GeminiCliClient().generate_json("same as backup", SIMPLE_SCHEMA)
    assert calls == [llm.GEMINI_CLI_FALLBACK_MODEL, llm.GEMINI_CLI_FALLBACK_MODEL]


def test_all_models_fail_preserves_first_error_and_second_timeout(monkeypatch, tmp_path):
    _clear_google_env(monkeypatch)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: "fake-gemini")
    monkeypatch.setattr(llm, "GEMINI_CLI_TIMEOUT", 63.0)
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_CLI_MODEL", "first-model-perm")

    backup = llm.GEMINI_CLI_FALLBACK_MODEL

    def fake_run(cmd, **kw):
        model = _flag_value(cmd, "-m", "--model")
        if model == "first-model-perm":
            return subprocess.CompletedProcess(cmd, 1, "", "Permission denied on first model")
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kw["timeout"])

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    with pytest.raises(llm.LlmError) as exc:
        llm.GeminiCliClient().generate_json("error then timeout", SIMPLE_SCHEMA)

    msg = str(exc.value)
    parts = [part.strip() for part in msg.split(";")]
    first_parts = [part for part in parts if "first-model-perm" in part]
    backup_parts = [part for part in parts if backup in part]
    assert first_parts and "Permission denied on first model" in first_parts[0]
    assert backup_parts and re.search(r"\b63\s+seconds?\b", backup_parts[0])


# 11. Workspace settings (.gemini/settings.json) and GEMINI_CLI_TRUST_WORKSPACE.


def _assert_valid_cli_settings(cwd: Path, expected_models: list[str]) -> dict:
    settings_path = cwd / ".gemini" / "settings.json"
    assert settings_path.is_file(), ".gemini/settings.json must exist while the CLI runs"
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)

    hooks_cfg = data.get("hooksConfig")
    assert isinstance(hooks_cfg, dict)
    assert hooks_cfg.get("enabled") is False, "user hooks must be turned off"

    context_cfg = data.get("context")
    assert isinstance(context_cfg, dict)
    ctx_name = context_cfg.get("fileName")
    assert isinstance(ctx_name, str) and ctx_name.strip(), "context.fileName must be a non-empty name"
    assert ctx_name.lower() != "gemini.md", "context.fileName must not be GEMINI.md"
    assert not (cwd / ctx_name).exists(), f"context.fileName {ctx_name!r} must not exist in cwd"
    assert not (cwd / "GEMINI.md").exists(), "GEMINI.md must not exist in cwd"

    model_cfgs = data.get("modelConfigs")
    assert isinstance(model_cfgs, dict)
    overrides = model_cfgs.get("customOverrides")
    assert isinstance(overrides, list) and overrides, "modelConfigs.customOverrides must be set"

    by_model = {}
    for entry in overrides:
        assert isinstance(entry, dict)
        match = entry.get("match")
        model_cfg = entry.get("modelConfig")
        assert isinstance(match, dict) and isinstance(model_cfg, dict)
        model_name = match.get("model")
        if isinstance(model_name, str):
            level = (
                model_cfg.get("generateContentConfig", {})
                .get("thinkingConfig", {})
                .get("thinkingLevel")
            )
            by_model[model_name] = level

    for model_name in expected_models:
        assert model_name in by_model, (
            f"missing thinkingLevel override for model {model_name!r}; got {by_model!r}"
        )
        assert by_model[model_name] in {"LOW", "MEDIUM"}, (
            f"model {model_name!r} thinkingLevel must be LOW or MEDIUM, got {by_model[model_name]!r}"
        )
    return data


@pytest.mark.parametrize(
    "override_env",
    [
        None,
        "",
        "custom-gemini-9",
        "  custom-gemini-9  ",
        llm.GEMINI_CLI_FALLBACK_MODEL,
    ],
)
def test_settings_json_disables_hooks_notes_and_caps_thinking_for_every_model(
    monkeypatch, tmp_path, override_env
):
    _clear_google_env(monkeypatch)
    monkeypatch.delenv("GEMINI_CLI_TRUST_WORKSPACE", raising=False)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: "fake-gemini")
    if override_env is not None:
        monkeypatch.setenv("PUBLIKCLIP_GEMINI_CLI_MODEL", override_env)

    client = llm.GeminiCliClient()
    expected_primary = (override_env or "").strip() or llm.GEMINI_CLI_MODEL_LARGE
    expected_models = list(dict.fromkeys((expected_primary, llm.GEMINI_CLI_FALLBACK_MODEL)))

    seen_settings_paths = []
    seen_models = []

    def fake_run(cmd, **kwargs):
        cwd = Path(kwargs["cwd"])
        asked_model = _flag_value(cmd, "-m", "--model")
        seen_models.append(asked_model)
        _assert_valid_cli_settings(cwd, expected_models + [asked_model])
        assert kwargs["env"].get("GEMINI_CLI_TRUST_WORKSPACE") == "true"
        seen_settings_paths.append(cwd / ".gemini" / "settings.json")
        # Fail first model twice (when there are two models) so we also verify settings on the backup model.
        if len(expected_models) > 1 and asked_model == expected_primary:
            return subprocess.CompletedProcess(cmd, 1, "", "Primary overloaded error")
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("check settings", SIMPLE_SCHEMA) == {"ok": True}
    assert set(seen_models) == set(expected_models)
    assert seen_settings_paths
    assert all(not p.exists() for p in seen_settings_paths)


@pytest.mark.parametrize(
    ("initial_trust", "with_key_dir", "with_override"),
    [
        (None, False, None),
        ("false", False, None),
        ("", False, None),
        ("0", True, None),
        (None, True, "custom-vertex-model"),
        ("false", False, "custom-oauth-model"),
    ],
)
def test_gemini_cli_trust_workspace_always_true_in_every_case(
    monkeypatch, tmp_path, initial_trust, with_key_dir, with_override
):
    _clear_google_env(monkeypatch)
    if initial_trust is None:
        monkeypatch.delenv("GEMINI_CLI_TRUST_WORKSPACE", raising=False)
    else:
        monkeypatch.setenv("GEMINI_CLI_TRUST_WORKSPACE", initial_trust)

    if with_key_dir:
        key_dir = tmp_path / "vertex-keys"
        key_dir.mkdir(exist_ok=True)
        _write_key_folder(key_dir, project_id="trust-proj", cap_usd=50.0, spent_usd=1.0)
        monkeypatch.setenv("PUBLIKCLIP_GEMINI_KEY_DIR", str(key_dir))

    if with_override:
        monkeypatch.setenv("PUBLIKCLIP_GEMINI_CLI_MODEL", with_override)

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(llm, "_cache_dir", lambda: cache_dir)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: "fake-gemini")

    client = llm.GeminiCliClient()
    assert client._env().get("GEMINI_CLI_TRUST_WORKSPACE") == "true"

    seen_envs = []

    def fake_run(cmd, **kwargs):
        seen_envs.append(dict(kwargs["env"]))
        return _ok_proc(cmd, '{"ok": true}')

    monkeypatch.setattr(llm, "_run_cli", fake_run)
    assert client.generate_json("trust check", SIMPLE_SCHEMA) == {"ok": True}
    assert seen_envs
    assert all(env.get("GEMINI_CLI_TRUST_WORKSPACE") == "true" for env in seen_envs)
