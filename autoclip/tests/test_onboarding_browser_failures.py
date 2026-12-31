"""Real-browser onboarding tests (Part 2): failure, safety, and recovery paths (OB2, OB4, OB6, OB8).

Covers:
  - Window closed before sign-in finishes -> closed, no ghost account, no staging folder left behind
  - Cancel while waiting -> stops watcher, no ghost account, no staging folder left behind
  - Wrong password page -> bot never touches login form, no ghost account on stop
  - 2FA, Captcha, and Bot-check pages -> bot never touches sensitive forms, shows visible window,
    states what the person must do, leaks no secrets (even if person enters 2FA code)
  - No internet -> ends cleanly without hanging for 10 minutes, no ghost account, no staging folder
  - Wrong account during re-auth -> wrong_account, posting forced off, retry with right handle succeeds
  - Person stops halfway and comes back "tomorrow" -> resumes cleanly with no ghost accounts
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from onb_fake_sites import (
    ALL_FAKE_SECRETS,
    LocalFakePlatformServer,
    assert_no_secret_leaks,
    poll_signin_until,
    read_hook_events,
    run_app,
    staging_dirs,
    unused_local_port,
    wait_for_hook_event,
    wait_for_server_event,
)


@pytest.fixture(autouse=True)
def guards():
    """Allow local 127.0.0.1 fake server and real Chromium; sitecustomize fences off external hosts."""
    yield


def _wait_staging_gone(home: Path, timeout_s: float = 5.0) -> list[Path]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        left = staging_dirs(home)
        if not left:
            return []
        time.sleep(0.1)
    return staging_dirs(home)


def test_ob2_ob8_closed_window_leaves_no_ghost_account_or_staging_dir(tmp_path: Path) -> None:
    """OB2/OB8: Closing the browser window before finishing ends in closed with 0 accounts and 0 staging dirs."""
    home = tmp_path / "home"
    events = tmp_path / "hook_events.jsonl"
    with LocalFakePlatformServer() as server:
        server.configure("youtube", mode="wait_forever")
        env_extra = {**server.env_urls(), "ONB_CLOSE_WINDOW_ON_LOAD": "1"}
        proc, start = run_app(
            home,
            "account-signin-start",
            "--platform",
            "youtube",
            events_path=events,
            env_extra=env_extra,
        )
        assert start["ok"] is True
        sid = start["session_id"]

        final, outs = poll_signin_until(
            home,
            sid,
            want_statuses={"closed", "error", "timeout", "connected"},
            events_path=events,
            env_extra=env_extra,
            timeout_s=20.0,
        )
        assert final.get("status") == "closed", f"expected closed after window close, got {final}"
        assert final.get("code") == "window_closed"
        assert final.get("error")

        _, st = run_app(home, "status", events_path=events, env_extra=server.env_urls())
        assert st["accounts"] == [], f"ghost account created after closed window: {st['accounts']}"
        assert _wait_staging_gone(home) == [], f"leftover staging folder after closed window: {staging_dirs(home)}"
        assert_no_secret_leaks(home, [proc.stdout, proc.stderr] + outs, ALL_FAKE_SECRETS)


def test_ob2_cancel_while_waiting_leaves_no_ghost_account_or_staging_dir(tmp_path: Path) -> None:
    """OB2: Cancelling a running sign-in stops the worker and cleans up any staging folder."""
    home = tmp_path / "home"
    events = tmp_path / "hook_events.jsonl"
    with LocalFakePlatformServer() as server:
        server.configure("instagram", mode="wait_forever")
        _, start = run_app(
            home,
            "account-signin-start",
            "--platform",
            "instagram",
            events_path=events,
            env_extra=server.env_urls(),
        )
        assert start["ok"] is True
        sid = start["session_id"]

        # Wait until the real browser has loaded the fake login page
        assert wait_for_server_event(server, "load", timeout_s=15.0) is not None, "login page never loaded"

        _, cancelled = run_app(
            home,
            "account-signin-cancel",
            "--session",
            sid,
            events_path=events,
            env_extra=server.env_urls(),
        )
        assert cancelled["ok"] is True
        assert cancelled.get("cancelled") is True

        _, st_sess = run_app(
            home,
            "account-signin-status",
            "--session",
            sid,
            events_path=events,
            env_extra=server.env_urls(),
        )
        assert st_sess.get("status") == "cancelled"

        _, st = run_app(home, "status", events_path=events, env_extra=server.env_urls())
        assert st["accounts"] == []
        leftover = _wait_staging_gone(home, timeout_s=5.0)
        assert leftover == [], f"OB2: staging folder left behind after cancel: {leftover}"


def test_ob8_wrong_password_page_never_touched_and_no_ghost_account(tmp_path: Path) -> None:
    """OB8: When login lands on a wrong-password error page, bot never touches the form and leaves no ghost account."""
    home = tmp_path / "home"
    events = tmp_path / "hook_events.jsonl"
    with LocalFakePlatformServer() as server:
        server.configure("tiktok", mode="wrong_password")
        _, start = run_app(
            home,
            "account-signin-start",
            "--platform",
            "tiktok",
            events_path=events,
            env_extra=server.env_urls(),
        )
        assert start["ok"] is True
        sid = start["session_id"]

        # Wait for the simulated person to submit the wrong password and land on ?err=wrong_password
        assert wait_for_server_event(server, "login_submitted", timeout_s=15.0) is not None
        deadline = time.monotonic() + 8.0
        saw_err_page = False
        while time.monotonic() < deadline:
            if any("err=wrong_password" in str(e.get("detail") or "") for e in server.get_events("load")):
                saw_err_page = True
                break
            time.sleep(0.1)
        assert saw_err_page, "never landed on wrong_password error page"

        # Verify status does NOT falsely claim connected while on wrong-password page
        _, cur = run_app(home, "account-signin-status", "--session", sid, events_path=events, env_extra=server.env_urls())
        assert cur.get("status") in ("waiting", "error"), f"unexpected status on wrong password: {cur}"
        assert cur.get("status") != "connected"
        assert server.get_events("bot_touch") == [], f"bot touched login form: {server.get_events('bot_touch')}"

        # Cancel/stop and verify clean state + zero secret leaks
        _, _ = run_app(home, "account-signin-cancel", "--session", sid, events_path=events, env_extra=server.env_urls())
        _, st = run_app(home, "status", events_path=events, env_extra=server.env_urls())
        assert st["accounts"] == []
        assert _wait_staging_gone(home) == []
        assert_no_secret_leaks(home, [str(cur)], ALL_FAKE_SECRETS)


@pytest.mark.parametrize(
    ("platform", "mode", "expected_url_part"),
    [
        ("instagram", "2fa", "/two_factor"),
        ("tiktok", "captcha", "/verify"),
        ("youtube", "bot_check", "/challenge"),
    ],
)
def test_ob4_ob8_never_works_around_2fa_captcha_or_bot_check_and_tells_person(
    tmp_path: Path,
    platform: str,
    mode: str,
    expected_url_part: str,
) -> None:
    """OB4/OB8: On 2FA, captcha, or bot-check pages, bot never clicks/types into the challenge,
    keeps visible window, states what the person must do, and never leaks 2FA codes.
    """
    home = tmp_path / "home"
    events = tmp_path / "hook_events.jsonl"
    with LocalFakePlatformServer() as server:
        server.configure(platform, mode=mode, person_type_2fa_code=(mode == "2fa"))
        _, start = run_app(
            home,
            "account-signin-start",
            "--platform",
            platform,
            events_path=events,
            env_extra=server.env_urls(),
        )
        assert start["ok"] is True
        sid = start["session_id"]

        # Wait until the challenge page actually loaded in Chromium
        deadline = time.monotonic() + 15.0
        loaded_challenge = False
        while time.monotonic() < deadline:
            if any(expected_url_part in str(e.get("detail") or "") for e in server.get_events("load")):
                loaded_challenge = True
                break
            time.sleep(0.1)
        assert loaded_challenge, f"challenge page {expected_url_part} never loaded; loads={server.get_events('load')}"

        # Poll status until detail updates to describe the security/verification check (up to 4s)
        poll_deadline = time.monotonic() + 4.5
        last_status: dict = {}
        outputs: list[str] = []
        while time.monotonic() < poll_deadline:
            proc, last_status = run_app(
                home,
                "account-signin-status",
                "--session",
                sid,
                events_path=events,
                env_extra=server.env_urls(),
            )
            outputs.extend([proc.stdout, proc.stderr])
            detail = str(last_status.get("detail") or "").lower()
            if any(k in detail for k in ("security", "verif", "captcha", "2fa", "check")):
                break
            time.sleep(0.25)

        try:
            assert last_status.get("status") != "connected", f"must not connect through {mode}: {last_status}"
            assert last_status.get("visible_window") is True
            launches = [e for e in read_hook_events(events) if e.get("kind") == "launch_persistent_context"]
            assert launches and launches[0].get("raw_headless") is False
            assert server.get_events("bot_touch") == [], f"OB4: bot touched {mode} form: {server.get_events('bot_touch')}"

            # OB4: must tell the person what to do (security/verification/captcha check)
            detail_low = str(last_status.get("detail") or "").lower()
            assert any(k in detail_low for k in ("security", "verif", "captcha", "2fa", "check")), (
                f"OB4: on {platform} {mode} page ({expected_url_part}), detail did not tell person what to do: {last_status!r}"
            )
        finally:
            run_app(home, "account-signin-cancel", "--session", sid, events_path=events, env_extra=server.env_urls())

        assert _wait_staging_gone(home) == []
        assert_no_secret_leaks(home, outputs, ALL_FAKE_SECRETS)


def test_ob8_no_internet_ends_in_clear_error_without_hanging(tmp_path: Path) -> None:
    """OB8: When offline / unreachable, sign-in ends in a clear error state promptly (does not sit waiting for 10 min)."""
    home = tmp_path / "home"
    events = tmp_path / "hook_events.jsonl"
    dead_port = unused_local_port()
    dead_url = f"http://127.0.0.1:{dead_port}/youtube/login"
    env_extra = {"AUTOCLIP_LOGIN_URL_YOUTUBE": dead_url}

    _, start = run_app(
        home,
        "account-signin-start",
        "--platform",
        "youtube",
        events_path=events,
        env_extra=env_extra,
    )
    assert start["ok"] is True
    sid = start["session_id"]

    # Wait up to 8s: OB8 requires a clear terminal state, not hanging in "waiting" for 10 minutes
    final, _ = poll_signin_until(
        home,
        sid,
        want_statuses={"error", "closed", "timeout"},
        events_path=events,
        env_extra=env_extra,
        timeout_s=8.0,
    )
    try:
        assert final.get("status") == "error", (
            f"OB8: no-internet sign-in hung in status={final.get('status')!r} instead of ending in a clear error state: {final}"
        )
        assert final.get("code") in ("offline", "no_internet", "network_error", "signin_failed"), f"unexpected code: {final}"
        assert final.get("error")
        _, st = run_app(home, "status", events_path=events, env_extra=env_extra)
        assert st["accounts"] == []
        assert _wait_staging_gone(home) == []
    finally:
        run_app(home, "account-signin-cancel", "--session", sid, events_path=events, env_extra=env_extra)
        _wait_staging_gone(home)


def test_ob6_ob8_wrong_account_forces_posting_off_and_retry_fixes(tmp_path: Path) -> None:
    """OB6/OB8: Signing into the wrong account during re-auth stores wrong_account, forces posting=false,
    and retrying with the right account restores connected.
    """
    home = tmp_path / "home"
    events = tmp_path / "hook_events.jsonl"
    with LocalFakePlatformServer() as server:
        # Step 1: Connect expected account
        server.configure("tiktok", mode="sign_in", handle="zz_expected_tt")
        _, start1 = run_app(home, "account-signin-start", "--platform", "tiktok", events_path=events, env_extra=server.env_urls())
        f1, o1 = poll_signin_until(home, start1["session_id"], want_statuses={"connected", "error", "closed"}, events_path=events, env_extra=server.env_urls())
        assert f1.get("status") == "connected"
        aid = f1["account"]["id"]

        # Step 2: User explicitly enables posting once
        _, set_on = run_app(home, "account-set", "--id", aid, "--posting", "true", events_path=events, env_extra=server.env_urls())
        assert set_on["ok"] is True and set_on["account"]["posting"] is True

        # Step 3: Re-auth on this account, but person signs into a DIFFERENT handle
        server.configure("tiktok", mode="wrong_account", handle="zz_expected_tt", wrong_handle="zz_intruder_tt")
        _, start2 = run_app(
            home,
            "account-signin-start",
            "--platform",
            "tiktok",
            "--id",
            aid,
            events_path=events,
            env_extra=server.env_urls(),
        )
        f2, o2 = poll_signin_until(home, start2["session_id"], want_statuses={"wrong_account", "connected", "error", "closed"}, events_path=events, env_extra=server.env_urls())
        assert f2.get("status") == "wrong_account", f"OB6: expected wrong_account, got {f2}"
        assert f2.get("handle_seen") == "zz_intruder_tt"
        assert f2.get("expected_handle") == "zz_expected_tt"
        assert f2["account"]["state"] == "wrong_account"
        assert f2["account"]["posting"] is False, "OB6: wrong_account must force posting off"

        _, st_wrong = run_app(home, "status", events_path=events, env_extra=server.env_urls())
        assert st_wrong["accounts"][0]["state"] == "wrong_account"
        assert st_wrong["accounts"][0]["posting"] is False

        # Step 4: Retry with the right handle -> restores connected (posting remains off until re-enabled)
        server.configure("tiktok", mode="sign_in", handle="zz_expected_tt")
        _, start3 = run_app(
            home,
            "account-signin-start",
            "--platform",
            "tiktok",
            "--id",
            aid,
            events_path=events,
            env_extra=server.env_urls(),
        )
        f3, o3 = poll_signin_until(home, start3["session_id"], want_statuses={"connected", "wrong_account", "error", "closed"}, events_path=events, env_extra=server.env_urls())
        assert f3.get("status") == "connected"
        assert f3["account"]["id"] == aid
        assert f3["account"]["state"] == "connected"
        assert f3["account"]["posting"] is False

        assert_no_secret_leaks(home, o1 + o2 + o3, ALL_FAKE_SECRETS)


def test_ob2_ob3_stop_halfway_and_come_back_tomorrow(tmp_path: Path) -> None:
    """Journey: person connects YouTube, starts Instagram and closes window halfway, leaves,
    and comes back 'tomorrow' (fresh subprocesses) to finish Instagram; YouTube is still connected.
    """
    home = tmp_path / "home"
    events = tmp_path / "hook_events.jsonl"
    with LocalFakePlatformServer() as server:
        # Day 1: set LLM + connect YouTube
        run_app(home, "set-llm", "--engine", "publik", events_path=events, env_extra=server.env_urls())
        server.configure("youtube", mode="sign_in", handle="zz_day1_yt", channel_id="UCzzDayOneChan0000000001")
        _, s1 = run_app(home, "account-signin-start", "--platform", "youtube", events_path=events, env_extra=server.env_urls())
        f1, _ = poll_signin_until(home, s1["session_id"], want_statuses={"connected", "error", "closed"}, events_path=events, env_extra=server.env_urls())
        assert f1.get("status") == "connected"
        yt_id = f1["account"]["id"]

        # Day 1: start Instagram, close window halfway, leave
        server.configure("instagram", mode="wait_forever")
        env_close = {**server.env_urls(), "ONB_CLOSE_WINDOW_ON_LOAD": "1"}
        _, s2 = run_app(home, "account-signin-start", "--platform", "instagram", events_path=events, env_extra=env_close)
        f2, _ = poll_signin_until(home, s2["session_id"], want_statuses={"closed", "error", "connected"}, events_path=events, env_extra=env_close)
        assert f2.get("status") == "closed"
        assert _wait_staging_gone(home) == []

        # Day 2 ("tomorrow"): fresh subprocesses check YouTube still connected, then finish Instagram
        server.configure("youtube", mode="check_cookie")
        _, chk_yt = run_app(home, "account-check", "--id", yt_id, events_path=events, env_extra=server.env_urls(check_mode=True))
        assert chk_yt["state"] == "connected"

        server.configure("instagram", mode="sign_in", handle="zz_day2_ig")
        _, s3 = run_app(home, "account-signin-start", "--platform", "instagram", events_path=events, env_extra=server.env_urls())
        f3, _ = poll_signin_until(home, s3["session_id"], want_statuses={"connected", "error", "closed"}, events_path=events, env_extra=server.env_urls())
        assert f3.get("status") == "connected"

        _, st = run_app(home, "status", events_path=events, env_extra=server.env_urls())
        assert len(st["accounts"]) == 2
        assert {a["platform"] for a in st["accounts"]} == {"youtube", "instagram"}
        assert all(a["state"] == "connected" and a["posting"] is False for a in st["accounts"])
