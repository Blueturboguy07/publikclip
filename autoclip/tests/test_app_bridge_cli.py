"""Subprocess end-to-end tests for `autoclip app <verb>` (rules AB1 to AB12).

Acts like the real desktop app and a real user: every command runs in a separate Python
process, prints exactly one JSON object line to stdout, and exits with code 0.
No real browser, network, ~/.autoclip, or external process is ever touched.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from abkit import (
    ACCOUNT_KEYS,
    BOT_KEYS,
    EMAIL_RE,
    EM_DASH,
    REAL_POPEN,
    TWELVE_VERBS,
    bot_pid_record,
    make_old_state_db,
    run_bridge,
    assert_readonly_sqlite_snapshot,
    hold_loop_lock,
    snapshot_dir,
)


# ---------------------------------------------------------------------------
# AB1: Single-line JSON contract and exit code 0 across verbs and errors
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_args",
    [
        (),
        ("not-a-real-verb",),
        ("--help",),
        ("-h",),
        ("status", "--help"),
        ("status", "--totally-unknown-flag"),
        ("account-add",),
        ("account-add", "--platform", "myspace", "--handle", "demo"),
        ("account-add", "--platform", "instagram"),
        ("account-connect",),
        ("account-check",),
        ("account-set",),
        ("account-remove",),
        ("set-llm",),
        ("set-llm", "--engine", "nonexistent_engine"),
        ("clip-set",),
        ("clip-set", "--id", "c1", "--action", "explode"),
        ("clip-job",),
        ("campaign-set",),
        ("campaign-set", "--id", "cr-1", "--action", "destroy"),
    ],
)
def test_ab1_bad_invocations_still_emit_one_json_line_and_exit_zero(tmp_path, bad_args):
    home = tmp_path / "home with spaces"
    home.mkdir()
    _, payload = run_bridge(home, *bad_args)
    assert payload["ok"] is False
    assert isinstance(payload["code"], str) and payload["code"]
    assert isinstance(payload["error"], str) and payload["error"]
    assert EM_DASH not in json.dumps(payload)


def test_ab1_all_twelve_verbs_are_recognized_not_unknown(tmp_path):
    """Every one of the 12 documented verbs is recognized by the dispatcher (never 'unknown_verb')."""
    home = tmp_path / "verbs home"
    home.mkdir()
    invocations = {
        "status": ("status",),
        "account-add": ("account-add", "--platform", "instagram", "--handle", "demo_user"),
        "account-connect": ("account-connect", "--id", "missing_acct"),
        "account-check": ("account-check", "--id", "missing_acct"),
        "account-set": ("account-set", "--id", "missing_acct", "--active", "false"),
        "account-remove": ("account-remove", "--id", "missing_acct"),
        "bot-start": ("bot-start", "--bogus-safe-check"),
        "bot-stop": ("bot-stop",),
        "set-llm": ("set-llm", "--engine", "claude"),
        "clip-set": ("clip-set", "--id", "missing_clip", "--action", "hold"),
        "clip-job": ("clip-job", "--id", "missing_clip"),
        "campaign-set": ("campaign-set", "--id", "missing_camp", "--action", "skip"),
    }
    assert tuple(invocations.keys()) == TWELVE_VERBS
    for verb, args in invocations.items():
        _, payload = run_bridge(home, *args)
        if not payload["ok"]:
            assert "unknown" not in payload["code"].lower() or "verb" not in payload["code"].lower(), (
                f"verb {verb!r} treated as unknown verb: {payload!r}"
            )


def test_ab1_no_secrets_or_emails_in_status_output(tmp_path):
    home = tmp_path / "redaction home"
    home.mkdir()
    secret_pw = "SuperSecretProxyPass987654"
    secret_email = "private.owner@example.org"
    (home / "accounts.yaml").write_text(
        f"settings:\n  llm: claude\naccounts:\n"
        f"  - id: ig_red\n"
        f"    platform: instagram\n"
        f"    handle: clean_creator\n"
        f"    profile_dir: profiles/ig_red\n"
        f"    proxy: http://proxyuser:{secret_pw}@127.0.0.1:8888\n"
        f"    active: true\n"
        f"    posting: false\n",
        encoding="utf-8",
    )
    from autoclip import config, db

    cfg = config.load(home)
    conn = db.connect(cfg)
    conn.execute(
        "INSERT INTO account_events(account_id, ts, kind, detail) VALUES (?,?,?,?)",
        ("ig_red", "2026-12-20T10:00:00+00:00", "login_required", f"Sign in for {secret_email} failed"),
    )
    conn.commit()
    conn.close()

    proc, payload = run_bridge(home, "status")
    assert payload["ok"] is True
    assert secret_pw not in proc.stdout
    assert secret_email not in proc.stdout
    assert not EMAIL_RE.search(proc.stdout), f"email leaked in status output: {proc.stdout!r}"


# ---------------------------------------------------------------------------
# AB2: First start with empty / missing home, strict read-only, locked DB
# ---------------------------------------------------------------------------

def test_ab2_first_start_missing_home_creates_nothing(tmp_path):
    home = tmp_path / "brand new missing home"
    assert not home.exists()
    _, payload = run_bridge(home, "status")
    assert payload["ok"] is True
    assert not home.exists(), "AB2 violation: status created missing AUTOCLIP_HOME directory"
    assert BOT_KEYS <= set(payload["bot"].keys())
    assert payload["bot"]["running"] in (False, None)
    assert payload["bot"]["pid"] is None
    assert payload["bot"]["posting_on"] is False
    assert payload["accounts"] == []
    assert "llm" in payload
    assert "desk" in payload


def test_ab2_first_start_empty_home_creates_no_files(tmp_path):
    home = tmp_path / "empty home dir"
    home.mkdir()
    _, payload = run_bridge(home, "status")
    assert payload["ok"] is True
    assert list(home.iterdir()) == [], f"AB2 violation: status created files: {list(home.iterdir())}"
    assert payload["accounts"] == []


def test_ab2_status_never_mutates_files_or_waits_for_held_loop_lock(tmp_path):
    from autoclip import config, db
    from autoclip.post import browser as B

    home = tmp_path / "readonly home with spaces"
    home.mkdir()
    (home / "accounts.yaml").write_text(
        "settings:\n  llm: gemini\naccounts:\n"
        "  - id: yt_ro\n"
        "    platform: youtube\n"
        "    handle: sample_yt\n"
        "    channel_id: UC1234567890123456789012\n"
        "    profile_dir: profiles/yt_ro\n"
        "    active: true\n"
        "    posting: false\n",
        encoding="utf-8",
    )
    cfg = config.load(home)
    conn = db.connect(cfg)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()

    lock_path = home / "loop.lock"
    with hold_loop_lock(lock_path):
        before = snapshot_dir(home)
        t0 = time.monotonic()
        _, payload = run_bridge(home, "status", use_home_flag=True)
        elapsed = time.monotonic() - t0
        after = snapshot_dir(home)

    assert elapsed < 10.0, f"status took {elapsed:.2f}s while loop.lock was held"
    assert payload["ok"] is True
    assert_readonly_sqlite_snapshot(before, after, "AB2 violation: status")
    assert len(payload["accounts"]) == 1
    acct = payload["accounts"][0]
    assert set(acct.keys()) == ACCOUNT_KEYS
    assert acct["views"] is None, "unknown views must be null, never 0"
    assert acct["last_checked_at"] is None


def test_ab2_status_with_missing_db_reports_null_unknowns_not_zero(tmp_path):
    home = tmp_path / "missing db home"
    home.mkdir()
    (home / "accounts.yaml").write_text(
        "accounts:\n"
        "  - id: ig_nodb\n"
        "    platform: instagram\n"
        "    handle: nodb_user\n"
        "    profile_dir: profiles/ig_nodb\n"
        "    active: true\n"
        "    posting: false\n",
        encoding="utf-8",
    )
    before = snapshot_dir(home)
    _, payload = run_bridge(home, "status")
    after = snapshot_dir(home)
    assert payload["ok"] is True
    assert not (home / "state.db").exists(), "AB2 violation: status created state.db"
    assert before == after
    acct = payload["accounts"][0]
    assert set(acct.keys()) == ACCOUNT_KEYS
    assert acct["state"] == "not_connected"
    assert acct["state_why"] == "Not checked yet"
    assert acct["views"] is None
    assert acct["posts_today"] is None
    assert acct["next_slot_at"] is None
    assert acct["last_checked_at"] is None


def test_ab2_locked_database_does_not_hang_or_crash(tmp_path):
    from autoclip import config, db

    home = tmp_path / "locked db home"
    home.mkdir()
    (home / "accounts.yaml").write_text(
        "accounts:\n"
        "  - id: ig_lock\n"
        "    platform: instagram\n"
        "    handle: lock_user\n"
        "    profile_dir: profiles/ig_lock\n"
        "    active: true\n"
        "    posting: false\n",
        encoding="utf-8",
    )
    cfg = config.load(home)
    conn = db.connect(cfg)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.commit()
    conn.close()

    locker = sqlite3.connect(str(home / "state.db"), isolation_level=None)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        t0 = time.monotonic()
        _, payload_status = run_bridge(home, "status", timeout=19.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 19.0
        assert isinstance(payload_status["ok"], bool)

        _, payload_clip = run_bridge(home, "clip-set", "--id", "c1", "--action", "hold", timeout=19.0)
        assert payload_clip["ok"] is False
        assert payload_clip["code"]
        assert payload_clip["error"]
    finally:
        try:
            locker.execute("ROLLBACK")
        except Exception:
            pass
        locker.close()


def test_ab2_first_start_flow_set_llm_and_add_account_on_empty_home(tmp_path):
    """Simulate a new user's first start: empty home -> status -> set-llm -> account-add -> status."""
    home = tmp_path / "first start user"
    home.mkdir()
    _, s0 = run_bridge(home, "status")
    assert s0["ok"] is True and s0["accounts"] == []

    _, llm_res = run_bridge(home, "set-llm", "--engine", "ollama")
    assert llm_res["ok"] is True

    _, add_res = run_bridge(home, "account-add", "--platform", "instagram", "--handle", "@NewCreator")
    assert add_res["ok"] is True
    assert add_res["account"]["active"] is True
    assert add_res["account"]["posting"] is False

    _, s1 = run_bridge(home, "status")
    assert s1["ok"] is True
    assert s1["llm"] == "ollama"
    assert len(s1["accounts"]) == 1
    assert s1["accounts"][0]["posting"] is False
    assert s1["accounts"][0]["state"] == "not_connected"
    assert s1["bot"]["posting_on"] is False


# ---------------------------------------------------------------------------
# AB5: Concurrent edits, hand-written YAML (comments, quoting, non-ASCII), broken YAML
# ---------------------------------------------------------------------------

HANDWRITTEN_YAML = """\
# Owner's hand-written accounts file - keep this header!
# Non-ASCII comment: café 日本語 Müller

settings:
  llm: 'claude'   # inline comment on llm
  timezone: "America/Los_Angeles"
  # commented_out: 42

accounts:
  - id: ig_cafe
    platform: 'instagram'
    handle: "café_clips"   # non-ASCII double-quoted handle
    niche: 'Müller & Söhne'
    profile_dir: "profiles/ig_cafe"
    active_hours: "09:00-23:00"
    active: true
    posting: false

  - id: yt_jp
    platform: "youtube"
    handle: '日本語チャンネル'
    channel_id: 'UC1234567890123456789012'
    niche: "gaming: 'retro'"
    profile_dir: profiles/yt_jp
    active: true
    posting: true
"""


def test_ab5_handwritten_yaml_preserves_comments_quoting_and_non_ascii(tmp_path):
    home = tmp_path / "yaml unicode home"
    home.mkdir()
    yfile = home / "accounts.yaml"
    yfile.write_text(HANDWRITTEN_YAML, encoding="utf-8")

    _, r1 = run_bridge(home, "set-llm", "--engine", "gemini")
    assert r1["ok"] is True

    _, r2 = run_bridge(home, "account-add", "--platform", "tiktok", "--handle", "new_tok_user")
    assert r2["ok"] is True
    new_id = r2["account"]["id"]

    _, r3 = run_bridge(home, "account-set", "--id", "ig_cafe", "--active", "false")
    assert r3["ok"] is True

    raw = yfile.read_text(encoding="utf-8")
    assert "# Owner's hand-written accounts file - keep this header!" in raw
    assert "# Non-ASCII comment: café 日本語 Müller" in raw
    assert "# commented_out: 42" in raw

    doc = yaml.safe_load(raw)
    assert doc["settings"]["llm_engine"] == "gemini"
    assert doc["settings"]["timezone"] == "America/Los_Angeles"
    by_id = {a["id"]: a for a in doc["accounts"]}
    assert by_id["ig_cafe"]["handle"] == "café_clips"
    assert by_id["ig_cafe"]["niche"] == "Müller & Söhne"
    assert by_id["ig_cafe"]["active"] is False
    assert by_id["ig_cafe"]["posting"] is False
    assert by_id["yt_jp"]["handle"] == "日本語チャンネル"
    assert by_id["yt_jp"]["niche"] == "gaming: 'retro'"
    assert by_id["yt_jp"]["posting"] is True
    assert by_id[new_id]["handle"] == "new_tok_user"
    assert by_id[new_id]["active"] is True
    assert by_id[new_id]["posting"] is False

    leftovers = [p.name for p in home.iterdir() if p.name.startswith("accounts.yaml") and p.name != "accounts.yaml"]
    assert leftovers == [] or all(name.endswith(".lock") for name in leftovers), f"leftover temp files: {leftovers}"


def test_ab5_two_concurrent_subprocess_edits_lose_neither_edit(tmp_path):
    """Two+ separate processes mutate accounts.yaml at the exact same moment; lock serializes them."""
    home = tmp_path / "concurrent yaml home"
    home.mkdir()
    yfile = home / "accounts.yaml"
    yfile.write_text(
        "# Keep this concurrent comment\nsettings:\n  llm: claude\naccounts:\n"
        "  - id: ig_seed\n    platform: instagram\n    handle: seed_user\n"
        "    profile_dir: profiles/ig_seed\n    active: true\n    posting: false\n",
        encoding="utf-8",
    )

    jobs = [
        ("account-add", "--platform", "instagram", "--handle", "concurrent_alpha"),
        ("account-add", "--platform", "youtube", "--handle", "concurrent_beta", "--channel-id", "UCaaaaaaaaaaaaaaaaaaaaaa"),
        ("set-llm", "--engine", "publik"),
        ("account-set", "--id", "ig_seed", "--active", "false"),
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futs = [pool.submit(run_bridge, home, *cmd) for cmd in jobs]
        results = [f.result(timeout=20.0) for f in futs]

    for (_, payload), cmd in zip(results, jobs):
        assert payload["ok"] is True, f"concurrent edit {cmd} failed: {payload!r}"

    raw = yfile.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    assert isinstance(doc, dict)
    assert doc["settings"]["llm_engine"] == "publik"
    handles = {a["handle"] for a in doc["accounts"]}
    assert {"seed_user", "concurrent_alpha", "concurrent_beta"} <= handles
    seed_entry = [a for a in doc["accounts"] if a["id"] == "ig_seed"][0]
    assert seed_entry["active"] is False
    assert "# Keep this concurrent comment" in raw


@pytest.mark.parametrize(
    "broken_text",
    [
        "accounts: [unclosed bracket\n  - id: bad\n",
        "- just\n- a\n- list\n",
        "accounts: 'not a list or mapping'\n",
        ":\n  : : :\n",
        "accounts:\n  - id: ig_at\n    platform: instagram\n    handle: @UnquotedAt\n",
    ],
)
def test_ab5_broken_accounts_yaml_fails_cleanly_without_overwriting(tmp_path, broken_text):
    home = tmp_path / "broken yaml home"
    home.mkdir()
    yfile = home / "accounts.yaml"
    yfile.write_text(broken_text, encoding="utf-8")
    before = yfile.read_bytes()

    for cmd in (
        ("status",),
        ("account-add", "--platform", "instagram", "--handle", "x"),
        ("set-llm", "--engine", "claude"),
        ("account-remove", "--id", "x"),
    ):
        _, payload = run_bridge(home, *cmd)
        assert isinstance(payload["ok"], bool)
        if cmd[0] != "status":
            assert payload["ok"] is False, f"{cmd} unexpectedly succeeded on broken YAML: {payload!r}"
        assert yfile.read_bytes() == before, f"{cmd} overwrote broken accounts.yaml"


# ---------------------------------------------------------------------------
# AB8: Subprocess --purge symlink and outside-folder protection
# ---------------------------------------------------------------------------

def test_ab8_subprocess_account_remove_purge_blocks_symlink_and_outside_dir(tmp_path):
    """End-to-end subprocess check of AB8: --purge never deletes a symlink target or outside folder."""
    home = tmp_path / "ab8 cli home"
    (home / "profiles").mkdir(parents=True)
    outside = tmp_path / "outside precious"
    outside.mkdir()
    (outside / "keep.txt").write_text("safe", encoding="utf-8")

    sym = home / "profiles" / "ig_sym_cli"
    has_sym = True
    try:
        os.symlink(outside, sym, target_is_directory=True)
    except OSError:
        has_sym = False

    accounts = [
        "  - id: ig_out_cli",
        "    platform: instagram",
        "    handle: out_cli",
        f"    profile_dir: {outside}",
        "    active: true",
        "    posting: false",
    ]
    if has_sym:
        accounts += [
            "  - id: ig_sym_cli",
            "    platform: instagram",
            "    handle: sym_cli",
            "    profile_dir: profiles/ig_sym_cli",
            "    active: true",
            "    posting: false",
        ]
    (home / "accounts.yaml").write_text("accounts:\n" + "\n".join(accounts) + "\n", encoding="utf-8")

    run_bridge(home, "account-remove", "--id", "ig_out_cli", "--purge")
    assert (outside / "keep.txt").exists(), "AB8 CLI violation: deleted outside profile directory"
    if has_sym:
        run_bridge(home, "account-remove", "--id", "ig_sym_cli", "--purge")
        assert (outside / "keep.txt").exists(), "AB8 CLI violation: deleted symlink target"
        assert sym.is_symlink(), "AB8 CLI violation: deleted symlink"


# ---------------------------------------------------------------------------
# AB9: A second bot with another --home must never be stopped (all 3 cases)
# ---------------------------------------------------------------------------

def test_ab9_subprocess_bot_stop_never_kills_second_bot_with_other_home(tmp_path):
    """Spawn a real harmless child process carrying `--home <other_home>` and test all three AB9 cases."""
    from autoclip.post import browser as B

    home_a = tmp_path / "bot_home_A"
    home_b = tmp_path / "bot_home_B"
    home_a.mkdir()
    home_b.mkdir()
    (home_a / "accounts.yaml").write_text("accounts: []\n", encoding="utf-8")

    dummy_cmd = [
        sys.executable,
        "-c",
        "import sys, time; time.sleep(60)",
        "-m",
        "autoclip",
        "loop",
        "--home",
        str(home_b.resolve()),
    ]
    other_bot = REAL_POPEN(dummy_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        # Case 1: valid JSON bot.pid pointing to the foreign bot -> ok: False, code: not_our_process
        (home_a / "bot.pid").write_text(bot_pid_record(other_bot.pid, home_a), encoding="utf-8")
        _, p1 = run_bridge(home_a, "bot-stop")
        assert p1["ok"] is False
        assert p1["code"] == "not_our_process", f"Case 1 expected not_our_process, got {p1!r}"
        time.sleep(0.15)
        assert other_bot.poll() is None, "AB9 CRITICAL VIOLATION (Case 1): killed foreign bot!"

        # Case 2: no usable bot.pid, only foreign bot running, loop.lock NOT held -> ok: True, running: False
        (home_a / "bot.pid").unlink()
        _, p2 = run_bridge(home_a, "bot-stop")
        assert p2["ok"] is True
        assert p2.get("running") is False
        time.sleep(0.15)
        assert other_bot.poll() is None, "AB9 CRITICAL VIOLATION (Case 2): killed foreign bot!"

        # Case 3: no usable bot.pid, only foreign bot running, loop.lock IS held -> ok: False, code: not_our_process
        with hold_loop_lock(home_a / "loop.lock"):
            _, p3 = run_bridge(home_a, "bot-stop")
        assert p3["ok"] is False
        assert p3["code"] == "not_our_process", f"Case 3 expected not_our_process, got {p3!r}"
        time.sleep(0.15)
        assert other_bot.poll() is None, "AB9 CRITICAL VIOLATION (Case 3): killed foreign bot!"
    finally:
        if other_bot.poll() is None:
            other_bot.terminate()
            try:
                other_bot.wait(timeout=5)
            except Exception:
                other_bot.kill()


# ---------------------------------------------------------------------------
# AB12: Older state.db without job_id / clip_index columns (subprocess)
# ---------------------------------------------------------------------------

def test_ab12_older_state_db_readonly_in_status_and_clip_job_then_migrates(tmp_path):
    home = tmp_path / "older db home"
    home.mkdir()
    (home / "accounts.yaml").write_text(
        "accounts:\n"
        "  - id: ig_old\n"
        "    platform: instagram\n"
        "    handle: old_user\n"
        "    profile_dir: profiles/ig_old\n"
        "    active: true\n"
        "    posting: false\n",
        encoding="utf-8",
    )
    clip_file = home / "clips" / "legacy clip.mp4"
    clip_file.parent.mkdir(parents=True)
    clip_file.write_bytes(b"fake-mp4")
    make_old_state_db(home / "state.db", clip_id="clip-old-1", clip_path=str(clip_file))

    before = snapshot_dir(home)

    _, st = run_bridge(home, "status")
    assert st["ok"] is True
    assert_readonly_sqlite_snapshot(before, snapshot_dir(home), "AB2/AB12 violation: status on older state.db")

    _, cj = run_bridge(home, "clip-job", "--id", "clip-old-1")
    assert cj["ok"] is False
    assert cj["code"] == "no_job", f"expected code='no_job' for legacy clip without job_id, got {cj!r}"
    assert_readonly_sqlite_snapshot(before, snapshot_dir(home), "AB12 violation: clip-job on older state.db")

    from autoclip import config, db

    cfg = config.load(home)
    conn = db.connect(cfg)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(clips)").fetchall()}
        assert {"job_id", "clip_index"} <= cols
        row = conn.execute("SELECT id, path, job_id, clip_index FROM clips WHERE id=?", ("clip-old-1",)).fetchone()
        assert row is not None
        assert row[0] == "clip-old-1"
        assert row[1] == str(clip_file)
        assert row[2] is None and row[3] is None
    finally:
        conn.close()
