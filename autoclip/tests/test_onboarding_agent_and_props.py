"""Onboarding tests (Part 3): blind `autoclip app next` agent path, OB7/AGENTS.md checks,
OB4 browser fallback order, and Hypothesis generated-input property tests (OB4, OB5, OB6, OB7).
"""
from __future__ import annotations

import json
import os
import shlex
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from autoclip import config as cfg_mod
from autoclip import signin as signin_mod
from autoclip.post import browser as post_browser
from onb_fake_sites import (
    ALL_FAKE_SECRETS,
    LocalFakePlatformServer,
    assert_no_secret_leaks,
    poll_signin_until,
    run_app,
    staging_dirs,
)


@pytest.fixture(autouse=True)
def guards():
    """Allow local 127.0.0.1 fake server and subprocess CLI calls; sitecustomize fences off external hosts."""
    yield


def _extract_next_cmd_args(next_payload: dict[str, Any]) -> list[str]:
    """Parse the exact CLI arguments after `autoclip app` strictly from what `autoclip app next` printed."""
    cmds = next_payload.get("commands") or []
    assert cmds, f"autoclip app next printed no commands: {next_payload}"
    first_cmd = cmds[0]["cmd"] if isinstance(cmds[0], dict) else str(cmds[0])
    tokens = shlex.split(first_cmd)
    assert len(tokens) >= 3 and tokens[0] == "autoclip" and tokens[1] == "app", (
        f"unexpected command printed by app next: {first_cmd!r}"
    )
    return tokens[2:]


def test_ob7_blind_agent_follows_app_next_from_empty_home_to_running_bot(tmp_path: Path) -> None:
    """OB7 Agent path: a blind script that knows ONLY what `autoclip app next` prints drives from
    a completely empty AUTOCLIP_HOME to a connected account, posting confirmed, and a running bot,
    with fake sign-in done by the 'person'. Also verifies read-only guarantee and clean bot-stop.
    """
    home = tmp_path / "empty_agent_home"
    events = tmp_path / "hook_events.jsonl"
    outputs: list[str] = []

    with LocalFakePlatformServer() as server:
        server.configure("youtube", mode="sign_in", handle="zz_agent_yt", channel_id="UCzzAgentChan00000000001")
        env_extra = server.env_urls()

        # 0. On completely nonexistent AUTOCLIP_HOME, `autoclip app next` MUST be strictly read-only
        assert not home.exists()
        proc0, nxt0 = run_app(home, "next", events_path=events, env_extra=env_extra)
        outputs.extend([proc0.stdout, proc0.stderr])
        assert nxt0["ok"] is True
        assert not home.exists(), "OB7: `autoclip app next` must be strictly read-only and never create AUTOCLIP_HOME"

        visited_stages: list[str] = []
        max_steps = 12
        started_bot = False
        try:
            for _ in range(max_steps):
                proc_n, nxt = run_app(home, "next", events_path=events, env_extra=env_extra)
                outputs.extend([proc_n.stdout, proc_n.stderr])
                assert nxt["ok"] is True
                stage = str(nxt.get("stage") or "")
                visited_stages.append(stage)

                if stage == "running":
                    assert nxt.get("ready") is True
                    break

                args = _extract_next_cmd_args(nxt)
                proc_c, res = run_app(home, *args, events_path=events, env_extra=env_extra)
                outputs.extend([proc_c.stdout, proc_c.stderr])
                assert res["ok"] is True, f"command {args!r} printed by app next failed: {res}"

                if args[0] == "bot-start":
                    started_bot = True
                if args[0] == "account-signin-start":
                    # Human finishes sign-in in the browser; agent follows the polling command printed by app next
                    sid = res["session_id"]
                    final, poll_outs = poll_signin_until(
                        home,
                        sid,
                        want_statuses={"connected", "pick_channel", "error", "closed"},
                        events_path=events,
                        env_extra=env_extra,
                        timeout_s=25.0,
                    )
                    outputs.extend(poll_outs)
                    assert final.get("status") == "connected", f"agent sign-in failed: {final}"
                    assert final["account"]["posting"] is False

            assert visited_stages[-1] == "running", f"agent never reached running stage: {visited_stages}"
            assert "choose_llm" in visited_stages
            assert "connect_account" in visited_stages
            assert "enable_posting" in visited_stages
            assert "start_bot" in visited_stages

            # Verify final status has connected account and running bot
            proc_st, st = run_app(home, "status", events_path=events, env_extra=env_extra)
            outputs.extend([proc_st.stdout, proc_st.stderr])
            assert st["ok"] is True
            assert st["bot"]["running"] is True
            assert len(st["accounts"]) == 1
            assert st["accounts"][0]["state"] == "connected"
            assert st["accounts"][0]["posting"] is True
        finally:
            if started_bot:
                run_app(home, "bot-stop", events_path=events, env_extra=env_extra)

        assert staging_dirs(home) == []
        assert_no_secret_leaks(home, outputs, ALL_FAKE_SECRETS)


def _assert_ob7_next_schema(payload: dict[str, Any], *, expect_human: bool) -> None:
    """Assert exact OB7 contract fields and types from docs/INVARIANTS.md."""
    assert payload.get("ok") is True, f"next failed: {payload}"
    for key in ("stage", "summary", "commands", "human_required", "why_human"):
        assert key in payload, f"OB7 contract missing key {key!r}: {sorted(payload.keys())}"
    assert isinstance(payload["stage"], str) and payload["stage"].strip()
    assert isinstance(payload["summary"], str) and payload["summary"].strip()
    assert isinstance(payload["commands"], list) and len(payload["commands"]) >= 1
    for item in payload["commands"]:
        assert isinstance(item, dict), f"command entry must be dict: {item!r}"
        assert isinstance(item.get("cmd"), str) and item["cmd"].strip()
        assert isinstance(item.get("description"), str) and item["description"].strip()
        assert isinstance(item.get("human_required"), bool)
    assert isinstance(payload["human_required"], bool)
    assert payload["human_required"] is expect_human, (
        f"OB7: stage={payload['stage']!r} returned human_required={payload['human_required']!r}, "
        f"expected {expect_human!r} (why_human={payload['why_human']!r})"
    )
    if expect_human:
        assert isinstance(payload["why_human"], str) and payload["why_human"].strip(), (
            f"OB7: stage={payload['stage']!r} has human_required=True but empty why_human: {payload}"
        )
    else:
        assert payload["why_human"] is None, (
            f"OB7: stage={payload['stage']!r} has human_required=False but non-null why_human: {payload['why_human']!r}"
        )


def test_ob7_app_next_contract_fields_and_human_required(tmp_path: Path) -> None:
    """OB7 + OB5 (docs/INVARIANTS.md): `autoclip app next` returns (stage, summary, commands, human_required, why_human)
    with exact types; human_required is true (with why_human) exactly for connect_account, finish_signin,
    fix_account when sign-in is needed, and enable_posting, and false for choose_llm, paused accounts,
    start_bot, and running.
    """
    from datetime import datetime, timezone
    from autoclip import appbridge

    home = tmp_path / "ob7_contract_home"

    # 1. Empty home -> choose_llm (agent step: human_required=False, strictly read-only)
    nxt_llm = appbridge.dispatch(cfg_mod.load(home), ["next"])
    assert not home.exists(), "OB7: next must remain strictly read-only"
    assert nxt_llm["stage"] == "choose_llm"
    _assert_ob7_next_schema(nxt_llm, expect_human=False)

    # 2. LLM set, 0 accounts -> connect_account (sign-in needed: human_required=True)
    assert appbridge.dispatch(cfg_mod.load(home), ["set-llm", "--engine", "claude"])["ok"] is True
    nxt_connect = appbridge.dispatch(cfg_mod.load(home), ["next"])
    assert nxt_connect["stage"] == "connect_account"
    _assert_ob7_next_schema(nxt_connect, expect_human=True)

    # 3. Pending waiting sign-in session -> finish_signin (sign-in needed: human_required=True)
    sdir = home / "signin_sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    sess_file = sdir / "si_fakewait01.json"
    sess_file.write_text(
        json.dumps({"session_id": "si_fakewait01", "platform": "youtube", "status": "waiting", "worker_pid": os.getpid()}),
        encoding="utf-8",
    )
    nxt_wait = appbridge.dispatch(cfg_mod.load(home), ["next"])
    assert nxt_wait["stage"] == "finish_signin"
    _assert_ob7_next_schema(nxt_wait, expect_human=True)
    sess_file.unlink()

    # 4. Finalize connected account (posting off by OB5)
    p1 = home / "profiles" / "_pending_ob7"
    p1.mkdir(parents=True, exist_ok=True)
    st_fin, pay_fin = signin_mod._finalize_account(cfg_mod.load(home), platform="youtube", handle="zz_ob7_yt", profile_dir=p1)
    assert st_fin == "connected"
    aid = pay_fin["account"]["id"]

    # 4a. Paused account -> fix_account (paused: agent can resume, human_required=False)
    assert appbridge.dispatch(cfg_mod.load(home), ["account-set", "--id", aid, "--active", "false"])["ok"] is True
    nxt_paused = appbridge.dispatch(cfg_mod.load(home), ["next"])
    assert nxt_paused["stage"] == "fix_account"
    _assert_ob7_next_schema(nxt_paused, expect_human=False)

    # 4b. Unpause and mark sign_in_again -> fix_account (sign-in needed: human_required=True + why_human)
    assert appbridge.dispatch(cfg_mod.load(home), ["account-set", "--id", aid, "--active", "true"])["ok"] is True
    cfg_now = cfg_mod.load(home)
    conn = appbridge._rw_db(cfg_now)
    try:
        signin_mod._save_account_check(
            conn,
            aid,
            state="sign_in_again",
            handle_seen=None,
            expected_handle="zz_ob7_yt",
            why="Session expired; sign in again.",
            checked_at=datetime.now(timezone.utc),
        )
    finally:
        conn.close()
    nxt_reauth = appbridge.dispatch(cfg_mod.load(home), ["next"])
    assert nxt_reauth["stage"] == "fix_account"
    _assert_ob7_next_schema(nxt_reauth, expect_human=True)

    # 4c. Restore connected with posting=False -> enable_posting (OB5 owner decision: human_required=True + why_human)
    conn = appbridge._rw_db(cfg_mod.load(home))
    try:
        signin_mod._save_account_check(
            conn,
            aid,
            state="connected",
            handle_seen="zz_ob7_yt",
            expected_handle="zz_ob7_yt",
            why="Connected.",
            checked_at=datetime.now(timezone.utc),
        )
    finally:
        conn.close()
    nxt_post = appbridge.dispatch(cfg_mod.load(home), ["next"])
    assert nxt_post["stage"] == "enable_posting"
    _assert_ob7_next_schema(nxt_post, expect_human=True)

    # 5. Posting enabled, bot stopped -> start_bot (agent step: human_required=False)
    assert appbridge.dispatch(cfg_mod.load(home), ["account-set", "--id", aid, "--posting", "true"])["ok"] is True
    nxt_start = appbridge.dispatch(cfg_mod.load(home), ["next"])
    assert nxt_start["stage"] == "start_bot"
    _assert_ob7_next_schema(nxt_start, expect_human=False)

    # 6. Bot running -> running (agent step: human_required=False)
    nxt_run = signin_mod.verb_next(
        cfg_mod.load(home),
        procs=lambda: [(99999, f"python -m autoclip --home {home} loop")],
    )
    assert nxt_run["stage"] == "running"
    _assert_ob7_next_schema(nxt_run, expect_human=False)


def test_ob4_browser_fallback_order_and_offline_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """OB4: resolve_browser picks Chrome -> Edge (on Windows) -> Playwright Chromium; offline install returns honest error."""
    fake_chrome = tmp_path / "chrome"
    fake_edge = tmp_path / "msedge"
    fake_pw = tmp_path / "chromium"
    for p in (fake_chrome, fake_edge, fake_pw):
        p.write_text("stub", encoding="utf-8")

    # 1. Chrome wins when all exist
    monkeypatch.setattr(post_browser, "find_chrome_executable", lambda: fake_chrome)
    monkeypatch.setattr(post_browser, "find_edge_executable", lambda: fake_edge)
    monkeypatch.setattr(post_browser, "find_playwright_chromium", lambda: fake_pw)
    spec = post_browser.resolve_browser()
    assert spec is not None and spec.kind == "chrome"

    # 2. Edge wins on Windows when Chrome is absent
    monkeypatch.setattr(post_browser, "find_chrome_executable", lambda: None)
    spec = post_browser.resolve_browser()
    assert spec is not None and spec.kind == "msedge"

    # 3. Playwright Chromium when Chrome & Edge absent
    monkeypatch.setattr(post_browser, "find_edge_executable", lambda: None)
    spec = post_browser.resolve_browser()
    assert spec is not None and spec.kind == "chromium"

    # 4. None when nothing installed
    monkeypatch.setattr(post_browser, "find_playwright_chromium", lambda: None)
    assert post_browser.resolve_browser() is None

    # 5. Offline error during install_chromium returns ok=False, code='offline'
    class _OfflineProc:
        def __init__(self, *a: Any, **k: Any) -> None:
            self.stdout = iter(["Error: getaddrinfo ENOTFOUND playwright.azureedge.net\n"])
            self.returncode = 1

        def wait(self, timeout: float | None = None) -> int:
            return 1

    monkeypatch.setattr(post_browser, "_installer_command", lambda: ["python", "-m", "patchright", "install", "chromium"])
    monkeypatch.setattr(post_browser.subprocess, "Popen", _OfflineProc)
    ok, code, msg = post_browser.install_chromium()
    assert ok is False
    assert code == "offline", f"expected offline code, got {code!r} ({msg!r})"


# ---- Hypothesis generated-input property tests (OB5, OB6, OB7) ----------------------------------------------

_HANDLE_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
_ODD_HANDLES = st.builds(
    lambda prefix, core, suffix: f"{prefix}{core}{suffix}",
    prefix=st.sampled_from(["", "@", "@@", "  ", " @"]),
    core=st.text(alphabet=_HANDLE_CHARS, min_size=2, max_size=20).filter(lambda s: any(c.isalnum() for c in s)),
    suffix=st.sampled_from(["", "  "]),
)


@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    platform=st.sampled_from(["youtube", "instagram", "tiktok"]),
    raw_handle=_ODD_HANDLES,
)
def test_prop_ob5_ob6_odd_handles_dedupe_and_keep_posting_off(
    tmp_path: Path,
    platform: str,
    raw_handle: str,
) -> None:
    """Generated odd handles: finalizing the same handle twice (with case/@/space noise) produces 1 account with posting=False."""
    home = tmp_path / f"h_{uuid.uuid4().hex[:10]}"
    cfg = cfg_mod.load(home)

    p1 = home / "profiles" / "_pending_s1"
    p1.mkdir(parents=True, exist_ok=True)
    (p1 / "marker.txt").write_text("p1", encoding="utf-8")

    st1, pay1 = signin_mod._finalize_account(cfg, platform=platform, handle=raw_handle, profile_dir=p1)
    assert st1 == "connected"
    acct1 = pay1["account"]
    assert acct1["posting"] is False, "OB5: new account must have posting=False"
    assert not acct1["handle"].startswith("@")

    # Second finalize with case-swapped + extra @ variation of same handle -> must NOT duplicate
    variant = "@" + raw_handle.strip().lstrip("@").swapcase()
    p2 = home / "profiles" / "_pending_s2"
    p2.mkdir(parents=True, exist_ok=True)
    (p2 / "marker.txt").write_text("p2", encoding="utf-8")

    st2, pay2 = signin_mod._finalize_account(cfg, platform=platform, handle=variant, profile_dir=p2)
    assert st2 == "connected"
    assert pay2["reconnected"] is True
    assert pay2["account"]["id"] == acct1["id"]

    reloaded = cfg_mod.load(home)
    same_plat = [a for a in reloaded.accounts if a.platform == platform]
    assert len(same_plat) == 1, f"OB6: duplicate account created for {raw_handle!r} and {variant!r}: {same_plat}"
    assert same_plat[0].posting is False


@settings(max_examples=15, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    ops=st.lists(
        st.sampled_from([
            ("status",),
            ("next",),
            ("browser-status",),
            ("set-llm", "--engine", "publik"),
            ("set-llm", "--engine", "claude"),
            ("set-llm", "--engine", "gemini"),
            ("set-llm", "--engine", "ollama"),
            ("bot-stop",),
            ("account-signin-cancel", "--session", "si_nonexistent99"),
        ]),
        min_size=3,
        max_size=10,
    )
)
def test_prop_ob7_random_command_orders_and_repeats_are_harmless(tmp_path: Path, ops: list[tuple[str, ...]]) -> None:
    """Generated command orders and repeats: every verb returns valid bridge JSON, exits 0, and repeats are harmless."""
    home = tmp_path / f"ops_{uuid.uuid4().hex[:10]}"
    from autoclip import appbridge

    last_llm: str | None = None
    for op in ops:
        res = appbridge.dispatch(cfg_mod.load(home), list(op))
        assert isinstance(res, dict) and isinstance(res.get("ok"), bool), f"bad response for {op}: {res}"
        # Repeat the exact same command immediately: OB7 says repeating a command is harmless
        res_repeat = appbridge.dispatch(cfg_mod.load(home), list(op))
        assert res_repeat["ok"] == res["ok"], f"repeat diverged for {op}: {res} vs {res_repeat}"
        if op[0] == "set-llm":
            assert res["ok"] is True
            last_llm = op[2]
        elif op[0] == "status":
            assert res["ok"] is True
            if last_llm is not None:
                assert res["llm"] == last_llm
