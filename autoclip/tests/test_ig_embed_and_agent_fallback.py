import subprocess

import pytest

from autoclip import fixer, track


def test_instagram_embed_parses_escaped_view_count_and_likes():
    parsed = track.parse_instagram(r'''<script>{\"video_view_count\":5}</script><a>1.2K likes</a>''')
    assert parsed["views"] == 5
    assert parsed["likes"] == 1200


def test_claude_agent_weekly_limit_falls_back_to_gemini(monkeypatch, tmp_path):
    monkeypatch.delenv("AUTOCLIP_NO_AGENT_FALLBACK", raising=False)
    monkeypatch.setattr(fixer.shutil, "which", lambda name: "/usr/bin/gemini" if name == "gemini" else None)
    monkeypatch.setattr(fixer.Path, "home", lambda: tmp_path)
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[0] == "claude":
            return subprocess.CompletedProcess(cmd, 1, "", "You've hit your weekly limit")
        return subprocess.CompletedProcess(cmd, 0, "patched", "")

    monkeypatch.setattr(fixer.subprocess, "run", run)
    result = fixer.ClaudeAgentRunner(["claude", "-p"]).run("prompt", tmp_path, 60, {"PATH": "/usr/bin"})
    assert result.ok
    assert calls[1][0] == ["/usr/bin/gemini", "-p", "", "--approval-mode", "auto_edit", "-m", "gemini-4-neon"]
    assert calls[1][1]["cwd"] == str(tmp_path)
    assert calls[1][1]["input"] == "prompt"


def test_fetch_public_metrics_sends_iframe_headers(monkeypatch):
    seen = []
    class FakeResp:
        def __init__(self, text, status_code=200, url=""):
            self.text = text
            self.status_code = status_code
            self.url = url
    class FakeClient:
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def get(self, url, headers=None):
            seen.append((url, headers))
            if url.endswith("/embed/captioned/"):
                return FakeResp(r"<script>{\"video_view_count\":9}</script>", url=url)
            return FakeResp("<html>login shell</html>", url=url)
    monkeypatch.setattr(track.httpx, "Client", FakeClient)
    res = track.fetch_public_metrics("instagram", "https://www.instagram.com/reel/DhGuq55MLAq/")
    assert res == {"views": 9, "likes": None, "comments": None, "source": "public_embed"}
    assert seen[1][1]["Sec-Fetch-Dest"] == "iframe"


def test_fixer_falls_back_when_claude_not_logged_in(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(fixer.shutil, "which", lambda name: "/usr/bin/gemini" if name == "gemini" else None)
    def run(cmd, **kw):
        calls.append(cmd)
        if "claude" in cmd[0]:
            return subprocess.CompletedProcess(cmd, 1, "Not logged in · Please run /login", "")
        return subprocess.CompletedProcess(cmd, 0, "patched via gemini", "")
    monkeypatch.setattr(fixer.subprocess, "run", run)
    res = fixer.ClaudeAgentRunner(["claude", "-p"]).run("fix", tmp_path, 30, {"PATH": "/usr/bin"})
    assert res.ok and len(calls) == 2


def _agent_command(monkeypatch, tmp_path, cmd):
    seen = []

    def run(argv, **kw):
        seen.append((list(argv), kw))
        return subprocess.CompletedProcess(argv, 0, "done", "")

    monkeypatch.setattr(fixer.subprocess, "run", run)
    assert fixer.ClaudeAgentRunner(cmd).run("fix", tmp_path, 30, {"PATH": "/usr/bin"}).ok
    return seen[0]


@pytest.mark.parametrize("exe", ["claude", "claude.exe", "/opt/bin/claude"])
def test_claude_agent_may_edit_only_inside_its_working_directory(monkeypatch, tmp_path, exe):
    argv, kw = _agent_command(monkeypatch, tmp_path, [exe, "-p", "--model", "m", "--permission-mode", "default"])
    assert argv[:5] == [exe, "-p", "--model", "m", "--permission-mode"]
    assert argv[-6:] == ["--restricted", "--strict-mcp-config", "--permission-mode", "acceptEdits", "--permission-prompts", "none"]
    assert not any("skip-permissions" in a or a in ("bypassPermissions", "--add-dir") for a in argv)
    assert kw["cwd"] == str(tmp_path) and kw["env"] == {"PATH": "/usr/bin"}


def test_a_command_that_is_not_claude_is_left_alone(monkeypatch, tmp_path):
    assert _agent_command(monkeypatch, tmp_path, ["my-agent", "--x"])[0] == ["my-agent", "--x"]


@pytest.mark.parametrize("arg", ["--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--add-dir",
                                 "--add-dir=/", "--settings", "--tools", "--allowedTools", "--allowed-tools=Bash", "--mcp-config"])
def test_an_agent_cmd_that_widens_the_access_is_refused_before_it_starts(monkeypatch, tmp_path, arg):
    monkeypatch.setattr(fixer.subprocess, "run", lambda *a, **k: pytest.fail("the agent was started"))
    with pytest.raises(fixer.FixerRefused, match=arg.split("=")[0]):
        fixer.ClaudeAgentRunner(["claude", "-p", arg, "x"]).run("fix", tmp_path, 30, {})
