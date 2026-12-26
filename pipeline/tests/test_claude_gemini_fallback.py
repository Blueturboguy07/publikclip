import json
import os
import subprocess

import pytest

from publikclip_pipeline.scoring import llm


@pytest.fixture(autouse=True)
def _reset_gemini_cli_missing_models():
    llm.GeminiCliClient._missing.clear()
    yield
    llm.GeminiCliClient._missing.clear()


def test_claude_quota_fallback_is_sticky(monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(llm, "claude_bin", lambda: "claude")
    monkeypatch.setattr(llm, "gemini_api_key", lambda: None)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: "gemini")
    calls = []

    class Fallback:
        def generate_json(self, prompt, schema, images=None):
            calls.append(prompt)
            return {"ok": True}

    client = llm.ClaudeClient()
    monkeypatch.setattr(client, "_run", lambda *a, **kw: (_ for _ in ()).throw(
        llm.LlmError("Claude Code call failed: You've hit your weekly limit · resets Dec 22, 3am (America/Chicago)")))
    monkeypatch.setattr(client, "_build_fallback", lambda: Fallback())
    schema = {"type": "object", "required": ["ok"]}
    assert client.generate_json("one", schema) == {"ok": True}
    assert client.generate_json("two", schema) == {"ok": True}
    assert calls == ["one", "two"]


def test_claude_generic_error_passthrough(monkeypatch):
    monkeypatch.setattr(llm, "claude_bin", lambda: "claude")
    client = llm.ClaudeClient()
    monkeypatch.setattr(client, "_run", lambda *a, **kw: (_ for _ in ()).throw(llm.LlmError("network unavailable")))
    monkeypatch.setattr(client, "_build_fallback", lambda: pytest.fail("unexpected fallback"))
    with pytest.raises(llm.LlmError, match="network unavailable"):
        client.generate_json("x", {"type": "object"})


def test_gemini_cli_vertex_utf8_sig_cap_and_json(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith("GOOGLE_") or key == "PUBLIKCLIP_GEMINI_KEY_DIR":
            monkeypatch.delenv(key, raising=False)
    home = tmp_path / "home"
    decoy = home / ".claude" / "unused-keys"
    decoy.mkdir(parents=True)
    (decoy / "gemini-sa.json").write_text('{"project_id":"decoy-project","private_key":"DO_NOT_PRINT"}', encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(llm.Path, "home", lambda: home)
    monkeypatch.setattr(llm, "gemini_cli_bin", lambda: "gemini")
    monkeypatch.setattr(llm, "_cache_dir", lambda: tmp_path / "cache")
    llm._cache_dir().mkdir()

    client = llm.GeminiCliClient()
    assert not any(k.startswith("GOOGLE_") for k in client._env())

    folder = tmp_path / "vertex-keys"
    folder.mkdir()
    sa = folder / "gemini-sa.json"
    sa.write_text('\ufeff{"project_id":"safe-project","private_key":"DO_NOT_PRINT"}', encoding="utf-8")
    (folder / "gemini_config.json").write_text('\ufeff{"cap_usd":10}', encoding="utf-8")
    (folder / "gemini_spend.json").write_text('\ufeff{"usd":2}', encoding="utf-8")
    monkeypatch.setenv("PUBLIKCLIP_GEMINI_KEY_DIR", str(folder))

    seen = {}

    def run(cmd, **kwargs):
        seen.update(kwargs["env"])
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"response": 'Here: {"ok": true}'}), "")

    monkeypatch.setattr(llm.subprocess, "run", run)
    assert client.generate_json('Reply with {"ok": true}', {"type": "object", "required": ["ok"]}) == {"ok": True}
    assert seen["GOOGLE_APPLICATION_CREDENTIALS"] == str(sa)
    assert seen["GOOGLE_GENAI_USE_VERTEXAI"] == "true"
    assert seen["GOOGLE_CLOUD_PROJECT"] == "safe-project"
    assert seen.get("GOOGLE_CLOUD_LOCATION")

    (folder / "gemini_spend.json").write_text('\ufeff{"usd":10}', encoding="utf-8")
    with pytest.raises(llm.LlmError, match="cap_usd reached") as exc:
        client._env()
    assert "DO_NOT_PRINT" not in str(exc.value)


def test_claude_not_logged_in_triggers_fallback():
    from publikclip_pipeline.scoring import llm
    assert llm._is_claude_limit_error("Not logged in · Please run /login")
