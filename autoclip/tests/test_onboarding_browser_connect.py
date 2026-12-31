"""Real-browser onboarding tests (Part 1): connect each platform, multi-channel YouTube,
Instagram pop-ups, persistence across restart, session ended, two accounts on one platform,
same handle twice, posting off, and secret-leak audit (OB2, OB3, OB5, OB6, OB8).

Drives the real CLI bridge (`python -m autoclip app ...`) and real Chromium through local
127.0.0.1 fake sign-in pages via AUTOCLIP_LOGIN_URL_* and AUTOCLIP_CHECK_URL_*.
"""
from __future__ import annotations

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
)


@pytest.fixture(autouse=True)
def guards():
    """Allow local 127.0.0.1 fake server and real Chromium; sitecustomize fences off external hosts."""
    yield


def _connect_one(
    home: Path,
    server: LocalFakePlatformServer,
    platform: str,
    events_path: Path,
    account_id: str | None = None,
) -> tuple[dict, list[str]]:
    outputs: list[str] = []
    args = ["account-signin-start", "--platform", platform]
    if account_id:
        args.extend(["--id", account_id])
    proc, start = run_app(home, *args, events_path=events_path, env_extra=server.env_urls())
    outputs.extend([proc.stdout, proc.stderr])
    assert start["ok"] is True, f"signin-start failed: {start}"
    assert start.get("visible_window") is True
    sid = start["session_id"]

    final, poll_outs = poll_signin_until(
        home,
        sid,
        want_statuses={"connected", "pick_channel", "wrong_account", "closed", "timeout", "error"},
        events_path=events_path,
        env_extra=server.env_urls(),
        timeout_s=25.0,
    )
    outputs.extend(poll_outs)
    return final, outputs


def test_ob2_ob5_connect_youtube_single_channel_and_secret_audit(tmp_path: Path) -> None:
    """OB2/OB5/OB8: One-click YouTube sign-in reads real handle + channel id, saves posting=false, leaks no secrets."""
    home = tmp_path / "home"
    events = tmp_path / "hook_events.jsonl"
    with LocalFakePlatformServer() as server:
        server.configure(
            "youtube",
            mode="sign_in",
            handle="zz_yt_solo",
            channel_id="UCzzSoloChannel000000001",
        )
        final, outputs = _connect_one(home, server, "youtube", events)
        assert final.get("status") == "connected", f"expected connected, got {final}"
        acct = final["account"]
        assert acct["platform"] == "youtube"
        assert acct["handle"] == "zz_yt_solo"
        assert acct["state"] == "connected"
        assert acct["active"] is True
        assert acct["posting"] is False, "OB5: connecting must never turn posting on"

        # Verify zero bot interaction with login form and zero external URLs
        assert server.get_events("bot_touch") == [], f"bot touched login form: {server.get_events('bot_touch')}"
        hook_evs = read_hook_events(events)
        assert [e for e in hook_evs if e.get("kind") == "blocked_external_url"] == []
        launches = [e for e in hook_evs if e.get("kind") == "launch_persistent_context"]
        assert launches and launches[0].get("raw_headless") is False, "OB3/OB4: interactive sign-in must request visible browser"
        assert staging_dirs(home) == [], f"leftover staging dirs: {staging_dirs(home)}"

        proc_st, st = run_app(home, "status", events_path=events, env_extra=server.env_urls())
        outputs.extend([proc_st.stdout, proc_st.stderr])
        assert st["ok"] is True
        assert len(st["accounts"]) == 1
        assert st["accounts"][0]["posting"] is False
        assert st["bot"]["posting_on"] is False

        assert_no_secret_leaks(home, outputs, ALL_FAKE_SECRETS)


def test_ob2_ob5_connect_youtube_multi_channel_pick(tmp_path: Path) -> None:
    """OB2/OB5: YouTube account with several channels pauses in pick_channel; picking saves chosen channel with posting off."""
    home = tmp_path / "home"
    events = tmp_path / "hook_events.jsonl"
    channels = [
        {"channel_id": "UCzzPersonalChan00000001", "handle": "zz_personal_yt", "title": "Personal Life"},
        {"channel_id": "UCzzClipsChannel00000002", "handle": "zz_clips_yt", "title": "Clips Studio"},
        {"channel_id": "UCzzBackupChan0000000003", "handle": "zz_backup_yt", "title": "Backup Vault"},
    ]
    with LocalFakePlatformServer() as server:
        server.configure("youtube", mode="multi_channel", channels=channels)
        final, outputs = _connect_one(home, server, "youtube", events)
        assert final.get("status") == "pick_channel", f"expected pick_channel, got {final}"
        listed = final.get("channels") or []
        assert len(listed) == 3
        assert {c["channel_id"] for c in listed} == {c["channel_id"] for c in channels}

        # Before picking, no account row should exist yet
        proc_mid, st_mid = run_app(home, "status", events_path=events, env_extra=server.env_urls())
        outputs.extend([proc_mid.stdout, proc_mid.stderr])
        assert st_mid["accounts"] == []

        # Pick channel #2
        sid = final["session_id"]
        proc_pick, picked = run_app(
            home,
            "account-signin-pick",
            "--session",
            sid,
            "--channel-id",
            "UCzzClipsChannel00000002",
            events_path=events,
            env_extra=server.env_urls(),
        )
        outputs.extend([proc_pick.stdout, proc_pick.stderr])
        assert picked["ok"] is True, f"pick failed: {picked}"
        acct = picked["account"]
        assert acct["platform"] == "youtube"
        assert acct["handle"] == "zz_clips_yt"
        assert acct["state"] == "connected"
        assert acct["posting"] is False
        assert staging_dirs(home) == []

        assert server.get_events("bot_touch") == []
        assert_no_secret_leaks(home, outputs, ALL_FAKE_SECRETS)


def test_ob2_ob5_connect_instagram_dismisses_post_login_popups(tmp_path: Path) -> None:
    """OB2/OB5: Instagram post-login popups ('Save login info?', 'Turn on Notifications') are dismissed automatically."""
    home = tmp_path / "home"
    events = tmp_path / "hook_events.jsonl"
    with LocalFakePlatformServer() as server:
        server.configure("instagram", mode="ig_popup", handle="zz_ig_popups")
        final, outputs = _connect_one(home, server, "instagram", events)
        assert final.get("status") == "connected", f"expected connected after IG popup dismissal, got {final}"
        acct = final["account"]
        assert acct["platform"] == "instagram"
        assert acct["handle"] == "zz_ig_popups"
        assert acct["state"] == "connected"
        assert acct["posting"] is False

        dismissed = [e.get("detail") for e in server.get_events("ig_popup_dismissed")]
        assert "save_login" in dismissed or "notifications" in dismissed, (
            f"expected bot to dismiss IG post-login popups, saw {dismissed}"
        )
        assert server.get_events("bot_touch") == []
        assert staging_dirs(home) == []
        assert_no_secret_leaks(home, outputs, ALL_FAKE_SECRETS)


def test_ob2_ob5_connect_tiktok(tmp_path: Path) -> None:
    """OB2/OB5: One-click TikTok sign-in reads real handle, saves posting=false, leaks no secrets."""
    home = tmp_path / "home"
    events = tmp_path / "hook_events.jsonl"
    with LocalFakePlatformServer() as server:
        server.configure("tiktok", mode="sign_in", handle="zz_tt_creator")
        final, outputs = _connect_one(home, server, "tiktok", events)
        assert final.get("status") == "connected", f"expected connected on TikTok, got {final}"
        acct = final["account"]
        assert acct["platform"] == "tiktok"
        assert acct["handle"] == "zz_tt_creator"
        assert acct["state"] == "connected"
        assert acct["posting"] is False
        assert server.get_events("bot_touch") == []
        assert staging_dirs(home) == []
        assert_no_secret_leaks(home, outputs, ALL_FAKE_SECRETS)


def test_ob3_ob4_persistence_across_app_restart_and_session_ended_reauth(tmp_path: Path) -> None:
    """OB3/OB4: Login persists across fresh app restart (headless check sends saved disk cookie);
    when platform ends the session, state becomes sign_in_again and 1-click re-auth restores connected.
    """
    home = tmp_path / "home"
    events = tmp_path / "hook_events.jsonl"
    with LocalFakePlatformServer() as server:
        server.configure("instagram", mode="sign_in", handle="zz_ig_persist")
        final, outputs = _connect_one(home, server, "instagram", events)
        assert final.get("status") == "connected", f"initial connect failed: {final}"
        aid = final["account"]["id"]

        # Switch server to check_cookie (no auto-login: only signed-in if browser sends saved cookie from disk!)
        server.configure("instagram", mode="check_cookie")
        events.unlink(missing_ok=True)

        # Simulated app restart: fresh subprocess status + headless account-check
        proc_st1, st1 = run_app(home, "status", events_path=events, env_extra=server.env_urls(check_mode=True))
        outputs.extend([proc_st1.stdout, proc_st1.stderr])
        assert st1["accounts"][0]["state"] == "connected"

        proc_chk1, chk1 = run_app(
            home,
            "account-check",
            "--id",
            aid,
            events_path=events,
            env_extra=server.env_urls(check_mode=True),
        )
        outputs.extend([proc_chk1.stdout, proc_chk1.stderr])
        assert chk1["ok"] is True
        assert chk1["state"] == "connected", f"OB3: cookie did not persist across restart: {chk1}"
        assert chk1["handle_seen"] == "zz_ig_persist"

        # OB4: headless check must request headless=True (no visible window)
        chk_launches = [e for e in read_hook_events(events) if e.get("kind") == "launch_persistent_context"]
        assert chk_launches and chk_launches[-1].get("raw_headless") is True, (
            f"OB3/OB4: account-check must run headless, saw {chk_launches}"
        )
        check_hits = server.get_events("check_hit")
        assert check_hits and check_hits[-1].get("has_cookie") is True, "browser did not send saved cookie from disk profile"

        # Now platform expires the session
        server.configure("instagram", mode="session_ended")
        proc_chk2, chk2 = run_app(
            home,
            "account-check",
            "--id",
            aid,
            events_path=events,
            env_extra=server.env_urls(check_mode=True),
        )
        outputs.extend([proc_chk2.stdout, proc_chk2.stderr])
        assert chk2["ok"] is True
        assert chk2["state"] == "sign_in_again", f"OB3: ended session must report sign_in_again, got {chk2}"

        proc_st2, st2 = run_app(home, "status", events_path=events, env_extra=server.env_urls(check_mode=True))
        outputs.extend([proc_st2.stdout, proc_st2.stderr])
        assert st2["accounts"][0]["state"] == "sign_in_again"

        # One-click re-auth on the same account id restores connected
        server.configure("instagram", mode="sign_in", handle="zz_ig_persist")
        re_final, re_outs = _connect_one(home, server, "instagram", events, account_id=aid)
        outputs.extend(re_outs)
        assert re_final.get("status") == "connected", f"re-auth failed: {re_final}"
        assert re_final.get("reconnected") is True
        assert re_final["account"]["id"] == aid
        assert re_final["account"]["state"] == "connected"
        assert re_final["account"]["posting"] is False

        assert_no_secret_leaks(home, outputs, ALL_FAKE_SECRETS)


def test_ob6_two_accounts_same_platform_and_same_handle_twice_dedupes(tmp_path: Path) -> None:
    """OB6: Two distinct accounts on one platform get separate profiles; connecting the same handle twice gives 1 account."""
    home = tmp_path / "home"
    events = tmp_path / "hook_events.jsonl"
    with LocalFakePlatformServer() as server:
        # Account 1 on TikTok
        server.configure("tiktok", mode="sign_in", handle="zz_alpha_tt", cookie_val="zz_cookie_alpha_1111")
        f1, o1 = _connect_one(home, server, "tiktok", events)
        assert f1.get("status") == "connected"
        id1 = f1["account"]["id"]

        # Account 2 on TikTok (different handle, different cookie)
        server.configure("tiktok", mode="sign_in", handle="zz_beta_tt", cookie_val="zz_cookie_beta_2222")
        f2, o2 = _connect_one(home, server, "tiktok", events)
        assert f2.get("status") == "connected"
        id2 = f2["account"]["id"]
        assert id1 != id2

        # Both profiles exist separately on disk and each holds its own cookie
        profiles_dir = home / "profiles"
        acct_dirs = [p for p in profiles_dir.iterdir() if p.is_dir() and not p.name.startswith("_pending_")]
        assert len(acct_dirs) == 2, f"OB6: expected 2 separate profiles, got {acct_dirs}"

        # Verify each profile independently stays connected as its OWN handle via headless check
        server.configure("tiktok", mode="check_cookie", cookie_val="zz_cookie_alpha_1111")
        _, c1 = run_app(home, "account-check", "--id", id1, events_path=events, env_extra=server.env_urls(check_mode=True))
        assert c1["state"] == "connected" and c1["handle_seen"] == "zz_alpha_tt"

        server.configure("tiktok", mode="check_cookie", cookie_val="zz_cookie_beta_2222")
        _, c2 = run_app(home, "account-check", "--id", id2, events_path=events, env_extra=server.env_urls(check_mode=True))
        assert c2["state"] == "connected" and c2["handle_seen"] == "zz_beta_tt"

        # Same handle twice (with uppercase + @ variation) must NOT create a 3rd account
        server.configure("tiktok", mode="sign_in", handle="@ZZ_ALPHA_TT", cookie_val="zz_cookie_alpha_3333")
        f3, o3 = _connect_one(home, server, "tiktok", events)
        assert f3.get("status") == "connected"
        assert f3.get("reconnected") is True
        assert f3["account"]["id"] == id1

        _, st = run_app(home, "status", events_path=events, env_extra=server.env_urls())
        assert len(st["accounts"]) == 2, f"OB6: same handle twice created duplicate account: {st['accounts']}"
        assert all(a["posting"] is False for a in st["accounts"]), "OB5: posting must stay off for every new account"
        assert staging_dirs(home) == []

        assert_no_secret_leaks(
            home,
            o1 + o2 + o3,
            ALL_FAKE_SECRETS + ("zz_cookie_alpha_1111", "zz_cookie_beta_2222", "zz_cookie_alpha_3333"),
        )
