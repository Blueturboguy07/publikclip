"""Independent verification tests for the repaired appeal claim, limits, and modes (AP25-AP30)."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sqlite3
import subprocess
from abkit import REAL_POPEN
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from autoclip import appbridge, appeal, db
from autoclip.config import load as load_cfg

AUTOCLIP_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = AUTOCLIP_DIR / "src"
TESTS_DIR = Path(__file__).resolve().parent


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_yaml(home: Path, mode: str = "auto", about: str = "", *, bare_mode: bool = False) -> Path:
    yml = home / "accounts.yaml"
    mode_val = mode if bare_mode else json.dumps(mode)
    yml.write_text(
        "accounts:\n"
        "  - id: yt-main\n"
        "    platform: youtube\n"
        "    handle: '@creator'\n"
        "    active: true\n"
        "    posting: true\n"
        "settings:\n"
        "  llm: gemini\n"
        "  appeals:\n"
        f"    mode: {mode_val}\n"
        f"    about: {json.dumps(about)}\n",
        encoding="utf-8",
    )
    return yml


def _seed_db(home: Path, campaign_title: str = "Creator Rewards") -> sqlite3.Connection:
    conn = db.connect(load_cfg(home))
    conn.execute(
        "INSERT OR REPLACE INTO campaigns(id, source, url, json, score, status, fetched_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "camp-1",
            "content_rewards",
            "https://contentrewards.example/c/1",
            json.dumps(
                {
                    "id": "camp-1",
                    "source": "content_rewards",
                    "url": "https://contentrewards.example/c/1",
                    "title": campaign_title,
                }
            ),
            4.0,
            "open",
            "2026-12-01T00:00:00Z",
        ),
    )
    conn.execute(
        "INSERT OR REPLACE INTO posts(id, clip_id, account_id, platform, post_url, posted_at, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (101, "clip-101", "yt-main", "youtube", "https://youtube.com/shorts/abc123", "2026-12-10T10:00:00Z", "posted"),
    )
    conn.commit()
    return conn


def _insert_appeal(
    conn: sqlite3.Connection,
    *,
    submission_id: str,
    state: str = "needs_review",
    verdict: str = "strong",
    draft: str = "Organic YouTube Shorts views confirmed in the attached Studio analytics PDF.",
    files: list[dict[str, Any]] | None = None,
    clip_title: str = "Rejected Clip",
    deadline_at: str | None = None,
    send_attempted_at: str | None = None,
    sent_at: str | None = None,
    org_verified: int = 0,
) -> None:
    now = datetime.now(timezone.utc)
    rej = _iso(now - timedelta(days=2))
    dl = deadline_at or _iso(now + timedelta(days=25))
    ts = _iso(now)
    conn.execute(
        """
        INSERT INTO appeals(
            submission_id, cr_submission_id, post_id, campaign_id, account_id, platform,
            clip_title, rejection_note, category, rejected_at, deadline_at, org_verified,
            state, verdict, reasons_json, next_time, draft, files_json,
            send_attempted_at, sent_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            submission_id,
            f"cr-{submission_id}",
            101,
            "camp-1",
            "yt-main",
            "youtube",
            clip_title,
            "Views look artificial",
            "views",
            rej,
            dl,
            org_verified,
            state,
            verdict,
            json.dumps(["Studio traffic sources show 86% Shorts feed organic views."]),
            "",
            draft,
            json.dumps(files or []),
            send_attempted_at,
            sent_at,
            ts,
            ts,
        ),
    )
    conn.commit()


def _utf16_truncate(text: str, max_units: int) -> str:
    """Simulate a real browser <textarea maxlength=N> counting UTF-16 code units."""
    out: list[str] = []
    units = 0
    for ch in text:
        u = len(ch.encode("utf-16-le")) // 2
        if units + u > max_units:
            break
        out.append(ch)
        units += u
    return "".join(out)


class _FakeTextarea:
    def __init__(self, maxlength: int = 500, *, clear_on_upload: bool = False) -> None:
        self.maxlength = maxlength
        self.clear_on_upload = clear_on_upload
        self._value = ""

    @property
    def first(self) -> _FakeTextarea:
        return self

    def count(self) -> int:
        return 1

    def get_attribute(self, name: str) -> str | None:
        if name == "maxlength":
            return str(self.maxlength)
        return None

    def click(self) -> None:
        pass

    def fill(self, value: str) -> None:
        norm = value.replace("\r\n", "\n").replace("\r", "\n")
        self._value = _utf16_truncate(norm, self.maxlength)

    def input_value(self) -> str:
        return self._value


class _FakeFileInput:
    def __init__(self, page: _FakePage) -> None:
        self._page = page

    @property
    def first(self) -> _FakeFileInput:
        return self

    def count(self) -> int:
        return 1

    def get_attribute(self, name: str) -> str | None:
        if name == "accept":
            return "image/*,video/*,.pdf"
        if name == "multiple":
            return ""
        return None

    def set_input_files(self, paths: Any) -> None:
        items = [paths] if isinstance(paths, str) else list(paths)
        for p in items:
            self._page.uploaded.append(Path(p).name)
        if self._page.textarea.clear_on_upload:
            self._page.textarea._value = self._page.textarea._value[:10]


class _FakeBody:
    def __init__(self, page: _FakePage) -> None:
        self._page = page

    def inner_text(self, timeout: int = 10_000) -> str:
        base = "Think this rejection is wrong?\nYou can appeal a clip only once.\nAppealed: Not yet\n"
        return base + "\n".join(self._page.uploaded)


class _FakeButton:
    def __init__(self, click_log: Path, worker_tag: str) -> None:
        self.click_log = click_log
        self.worker_tag = worker_tag
        self.clicks = 0

    def click(self) -> None:
        self.clicks += 1
        with open(self.click_log, "a", encoding="utf-8") as fh:
            fh.write(f"{self.worker_tag}:{os.getpid()}:{time.time():.6f}\n")
            fh.flush()


class _FakePage:
    """Fake Playwright page that enforces UTF-16 maxlength and records clicks on disk."""

    def __init__(self, click_log: Path, worker_tag: str = "w", *, maxlength: int = 500, clear_on_upload: bool = False) -> None:
        self.textarea = _FakeTextarea(maxlength=maxlength, clear_on_upload=clear_on_upload)
        self.file_input = _FakeFileInput(self)
        self.start_btn = _FakeButton(click_log, worker_tag)
        self.uploaded: list[str] = []

    def locator(self, selector: str) -> Any:
        if "textarea" in selector:
            return self.textarea
        if "type='file'" in selector or 'type="file"' in selector:
            return self.file_input
        if selector == "body":
            return _FakeBody(self)
        raise AssertionError(f"Unexpected selector: {selector}")

    def wait_for_timeout(self, ms: int) -> None:
        pass


def _make_fake_page_sender(click_log: Path, worker_tag: str = "w", *, maxlength: int = 500, delay_before_click: float = 0.0, clear_on_upload: bool = False):
    def sender(appeal_row: dict[str, Any], draft: str, files: list[dict[str, Any]], before_final_click) -> dict[str, Any]:
        page = _FakePage(click_log, worker_tag, maxlength=maxlength, clear_on_upload=clear_on_upload)
        form_res = appeal.fill_and_verify_appeal_form(
            page,
            draft,
            files,
            initial_body_text=page.locator("body").inner_text(),
            max_upload_files=appeal.MAX_UPLOAD_FILES,
        )
        if not form_res.get("ok"):
            return {**form_res, "ok": False, "clicked": False}
        if delay_before_click > 0:
            time.sleep(delay_before_click)
        before_final_click({"case_id": f"case-{worker_tag}"})
        page.start_btn.click()
        return {"ok": True, "clicked": True, "details": {"case_id": f"case-{worker_tag}"}}

    return sender


def _spawn_worker(code: str, env_extra: dict[str, str] | None = None) -> subprocess.Popen[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{AUTOCLIP_DIR}{os.pathsep}{TESTS_DIR}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if env_extra:
        env.update(env_extra)
    return REAL_POPEN(
        [sys.executable, "-c", code],
        cwd=str(AUTOCLIP_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_file(path: Path, timeout_s: float = 35.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    raise TimeoutError(f"Timed out waiting for {path}")


# ---------------------------------------------------------------------------
# 1. Two real OS processes sending at the same moment for one submission
# ---------------------------------------------------------------------------


def test_two_real_processes_racing_on_same_submission_click_at_most_once(tmp_path: Path) -> None:
    home = tmp_path / "mp_race"
    home.mkdir()
    _write_yaml(home, mode="auto")
    conn = _seed_db(home)
    _insert_appeal(conn, submission_id="sub-mp-race", state="needs_review")
    conn.close()

    click_log = tmp_path / "clicks.log"
    go_flag = tmp_path / "go.flag"
    ready1 = tmp_path / "ready1.flag"
    ready2 = tmp_path / "ready2.flag"

    worker_script = """
import json, os, sys, time
from pathlib import Path
from autoclip import appeal, db
from autoclip.config import load as load_cfg
from test_appeal_verify import _make_fake_page_sender

home = Path(os.environ["AUTOCLIP_HOME"])
ready = Path(os.environ["READY_FILE"])
go = Path(os.environ["GO_FILE"])
click_log = Path(os.environ["CLICK_LOG"])
tag = os.environ["WORKER_TAG"]

cfg = load_cfg(home)
conn = db.connect(cfg)
ready.write_text("ready", encoding="utf-8")
while not go.exists():
    time.sleep(0.005)
sender = _make_fake_page_sender(click_log, worker_tag=tag, delay_before_click=0.15)
res = appeal.send_appeal(conn, cfg, "sub-mp-race", sender=sender)
conn.close()
print(json.dumps(res))
"""
    p1 = _spawn_worker(
        worker_script,
        {
            "AUTOCLIP_HOME": str(home),
            "READY_FILE": str(ready1),
            "GO_FILE": str(go_flag),
            "CLICK_LOG": str(click_log),
            "WORKER_TAG": "proc1",
        },
    )
    p2 = _spawn_worker(
        worker_script,
        {
            "AUTOCLIP_HOME": str(home),
            "READY_FILE": str(ready2),
            "GO_FILE": str(go_flag),
            "CLICK_LOG": str(click_log),
            "WORKER_TAG": "proc2",
        },
    )
    try:
        _wait_file(ready1)
        _wait_file(ready2)
        go_flag.write_text("go", encoding="utf-8")
        out1, err1 = p1.communicate(timeout=45)
        out2, err2 = p2.communicate(timeout=45)
    finally:
        for p in (p1, p2):
            if p.poll() is None:
                p.kill()

    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2
    r1 = json.loads(out1.strip().splitlines()[-1])
    r2 = json.loads(out2.strip().splitlines()[-1])

    clicks = click_log.read_text(encoding="utf-8").splitlines() if click_log.exists() else []
    assert len(clicks) == 1, f"Expected exactly 1 click, got {len(clicks)}: {clicks}"
    assert sum(1 for r in (r1, r2) if r.get("ok")) == 1, f"r1={r1}, r2={r2}"
    assert sum(1 for r in (r1, r2) if not r.get("ok")) == 1, f"r1={r1}, r2={r2}"

    conn = db.connect(load_cfg(home))
    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub-mp-race'").fetchone())
    # A third attempt after completion must also never click
    r3 = appeal.send_appeal(conn, load_cfg(home), "sub-mp-race", sender=_make_fake_page_sender(click_log, "proc3"))
    conn.close()
    assert row["state"] == "sent"
    assert row["send_claimed"] == 0
    assert row["send_attempted_at"] is not None
    assert row["sent_at"] is not None
    assert r3["ok"] is False
    assert len(click_log.read_text(encoding="utf-8").splitlines()) == 1


# ---------------------------------------------------------------------------
# 2. Process killed BEFORE the click (may be tried again) and AT the click (never again)
# ---------------------------------------------------------------------------


def test_process_killed_before_click_can_be_retried_cleanly(tmp_path: Path) -> None:
    home = tmp_path / "kill_before"
    home.mkdir()
    _write_yaml(home, mode="ask")
    conn = _seed_db(home)
    _insert_appeal(conn, submission_id="sub-kill-pre", state="needs_review")
    conn.close()

    click_log = tmp_path / "clicks.log"
    entered = tmp_path / "entered.flag"

    victim_script = """
import os, time
from pathlib import Path
from autoclip import appeal, db
from autoclip.config import load as load_cfg

home = Path(os.environ["AUTOCLIP_HOME"])
entered = Path(os.environ["ENTERED_FILE"])
cfg = load_cfg(home)
conn = db.connect(cfg)

def stalled_before_click(row, draft, files, before_final_click):
    entered.write_text("in_sender", encoding="utf-8")
    time.sleep(30)
    return {"ok": True}

appeal.send_appeal(conn, cfg, "sub-kill-pre", sender=stalled_before_click)
"""
    victim = _spawn_worker(
        victim_script,
        {"AUTOCLIP_HOME": str(home), "ENTERED_FILE": str(entered)},
    )
    try:
        _wait_file(entered)
        conn = db.connect(load_cfg(home))
        mid = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub-kill-pre'").fetchone())
        conn.close()
        assert mid["send_claimed"] == 1
        assert mid["send_attempted_at"] is None
        os.kill(victim.pid, signal.SIGKILL)
        victim.wait(timeout=10)
    finally:
        if victim.poll() is None:
            victim.kill()

    assert not click_log.exists()

    # Now a second process retries and must succeed with 1 click
    cfg = load_cfg(home)
    conn = db.connect(cfg)
    res = appeal.send_appeal(conn, cfg, "sub-kill-pre", sender=_make_fake_page_sender(click_log, "retry"))
    row = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub-kill-pre'").fetchone())
    conn.close()

    assert res["ok"] is True, res
    assert row["state"] == "sent"
    assert row["send_claimed"] == 0
    assert len(click_log.read_text(encoding="utf-8").splitlines()) == 1


def test_process_killed_at_click_never_retries_automatically_or_via_bridge_or_cli(tmp_path: Path) -> None:
    home = tmp_path / "kill_at"
    home.mkdir()
    _write_yaml(home, mode="auto")
    conn = _seed_db(home)
    # Seed one already-sent appeal so first-appeal gate does not mask auto-send check
    _insert_appeal(
        conn,
        submission_id="sub-earlier",
        state="sent",
        send_attempted_at="2026-12-20T00:00:00Z",
        sent_at="2026-12-20T00:01:00Z",
    )
    _insert_appeal(conn, submission_id="sub-kill-at", state="ready")
    conn.close()

    click_log = tmp_path / "clicks.log"
    clicked_flag = tmp_path / "clicked.flag"

    victim_script = """
import os, time
from pathlib import Path
from autoclip import appeal, db
from autoclip.config import load as load_cfg

home = Path(os.environ["AUTOCLIP_HOME"])
click_log = Path(os.environ["CLICK_LOG"])
clicked_flag = Path(os.environ["CLICKED_FLAG"])
cfg = load_cfg(home)
conn = db.connect(cfg)

def die_at_click(row, draft, files, before_final_click):
    before_final_click({"case_id": "case-at-click"})
    with open(click_log, "a", encoding="utf-8") as fh:
        fh.write(f"victim:{os.getpid()}\\n")
        fh.flush()
    clicked_flag.write_text("clicked", encoding="utf-8")
    time.sleep(30)
    return {"ok": True}

appeal.send_appeal(conn, cfg, "sub-kill-at", sender=die_at_click)
"""
    victim = _spawn_worker(
        victim_script,
        {
            "AUTOCLIP_HOME": str(home),
            "CLICK_LOG": str(click_log),
            "CLICKED_FLAG": str(clicked_flag),
        },
    )
    try:
        _wait_file(clicked_flag)
        conn = db.connect(load_cfg(home))
        mid = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub-kill-at'").fetchone())
        conn.close()
        assert mid["state"] == "sending"
        assert mid["send_attempted_at"] is not None
        os.kill(victim.pid, signal.SIGKILL)
        victim.wait(timeout=10)
    finally:
        if victim.poll() is None:
            victim.kill()

    cfg = load_cfg(home)
    # 1. Bridge send refuses
    b_res = appbridge.verb_appeal_send(cfg, appeal_id="sub-kill-at", sender=_make_fake_page_sender(click_log, "bridge"))
    assert b_res["ok"] is False
    assert b_res["code"] == "already_sent"

    # 2. Loop (run_stage) refuses to re-click and reconciles sending -> send_uncertain
    conn = db.connect(cfg)
    stage_res = appeal.run_stage(
        conn,
        cfg,
        sender=_make_fake_page_sender(click_log, "loop"),
        outcome_reader=lambda *a, **k: None,
        notifier=lambda *a, **k: None,
    )
    assert stage_res["sent"] == 0
    after_loop = dict(conn.execute("SELECT * FROM appeals WHERE submission_id='sub-kill-at'").fetchone())
    assert after_loop["state"] == "send_uncertain"

    # 3. Direct/CLI send_appeal even with force=True refuses
    c_res = appeal.send_appeal(conn, cfg, "sub-kill-at", force=True, sender=_make_fake_page_sender(click_log, "cli"))
    conn.close()
    assert c_res["ok"] is False

    # 4. Bridge show reports already_tried=True and can_send=False
    show = appbridge.verb_appeal_show(cfg, appeal_id="sub-kill-at")
    assert show["ok"] is True
    assert show["appeal"]["state"] == "send_uncertain"
    assert show["appeal"]["already_tried"] is True
    assert show["appeal"]["can_send"] is False

    # Exactly 1 click ever happened (from the killed process)
    assert len(click_log.read_text(encoding="utf-8").splitlines()) == 1


# ---------------------------------------------------------------------------
# 3. App bridge + loop + CLI all sharing one claim
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("holder", ["app", "loop", "cli"])
def test_app_loop_and_cli_share_one_claim(tmp_path: Path, holder: str) -> None:
    home = tmp_path / f"shared_{holder}"
    home.mkdir()
    _write_yaml(home, mode="auto")
    conn = _seed_db(home)
    # Seed an earlier sent appeal so the loop is allowed to auto-send `sub-shared`
    _insert_appeal(
        conn,
        submission_id="sub-prior",
        state="sent",
        send_attempted_at="2026-12-20T00:00:00Z",
        sent_at="2026-12-20T00:01:00Z",
    )
    _insert_appeal(conn, submission_id="sub-shared", state="ready")
    conn.close()

    click_log = tmp_path / f"clicks_{holder}.log"
    entered = tmp_path / f"entered_{holder}.flag"
    release = tmp_path / f"release_{holder}.flag"

    holder_script = """
import json, os, time
from pathlib import Path
from autoclip import appbridge, appeal, db
from autoclip.config import load as load_cfg
from test_appeal_verify import _make_fake_page_sender

home = Path(os.environ["AUTOCLIP_HOME"])
entered = Path(os.environ["ENTERED_FILE"])
release = Path(os.environ["RELEASE_FILE"])
click_log = Path(os.environ["CLICK_LOG"])
holder = os.environ["HOLDER"]
cfg = load_cfg(home)

base_sender = _make_fake_page_sender(click_log, worker_tag=holder)

def gated_sender(row, draft, files, before_final_click):
    entered.write_text("holding", encoding="utf-8")
    deadline = time.monotonic() + 15.0
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return base_sender(row, draft, files, before_final_click)

if holder == "app":
    res = appbridge.verb_appeal_send(cfg, appeal_id="sub-shared", sender=gated_sender)
elif holder == "loop":
    conn = db.connect(cfg)
    res = appeal.run_stage(conn, cfg, sender=gated_sender, outcome_reader=lambda *a, **k: None, notifier=lambda *a, **k: None)
    conn.close()
elif holder == "cli":
    # Patch appeal.submit_appeal_in_browser? No: _cmd_send calls send_appeal; test real _cmd_send via monkeypatch of submit_appeal_in_browser
    import argparse
    orig = appeal.submit_appeal_in_browser
    def fake_browser(cfg_, ctx_, draft_, files_, before_click_):
        return gated_sender(ctx_, draft_, files_, before_click_)
    appeal.submit_appeal_in_browser = fake_browser
    try:
        rc = appeal._cmd_send(cfg, argparse.Namespace(id="sub-shared", dry_run=False, force=False, json=True))
    finally:
        appeal.submit_appeal_in_browser = orig
    res = {"rc": rc}
print(json.dumps(res))
"""
    proc = _spawn_worker(
        holder_script,
        {
            "AUTOCLIP_HOME": str(home),
            "ENTERED_FILE": str(entered),
            "RELEASE_FILE": str(release),
            "CLICK_LOG": str(click_log),
            "HOLDER": holder,
        },
    )
    try:
        _wait_file(entered)
        cfg = load_cfg(home)
        # While `holder` holds the claim, ALL THREE entry points must be blocked with 0 clicks
        app_try = appbridge.verb_appeal_send(cfg, appeal_id="sub-shared", sender=_make_fake_page_sender(click_log, "contender-app"))
        assert app_try["ok"] is False

        conn = db.connect(cfg)
        loop_try = appeal.run_stage(
            conn,
            cfg,
            sender=_make_fake_page_sender(click_log, "contender-loop"),
            outcome_reader=lambda *a, **k: None,
            notifier=lambda *a, **k: None,
        )
        assert loop_try["sent"] == 0

        cli_try = appeal.send_appeal(conn, cfg, "sub-shared", sender=_make_fake_page_sender(click_log, "contender-cli"))
        conn.close()
        assert cli_try["ok"] is False
        assert cli_try.get("reason") == "send_in_progress"
        assert not click_log.exists()

        release.write_text("go", encoding="utf-8")
        out, err = proc.communicate(timeout=45)
    finally:
        if proc.poll() is None:
            proc.kill()

    assert proc.returncode == 0, err
    clicks = click_log.read_text(encoding="utf-8").splitlines() if click_log.exists() else []
    assert len(clicks) == 1, f"holder={holder}: expected 1 click, got {clicks}"
    assert clicks[0].startswith(f"{holder}:")

    # After holder finishes, all three entry points still add 0 clicks
    cfg = load_cfg(home)
    assert appbridge.verb_appeal_send(cfg, appeal_id="sub-shared", sender=_make_fake_page_sender(click_log, "after-app"))["ok"] is False
    conn = db.connect(cfg)
    assert appeal.run_stage(conn, cfg, sender=_make_fake_page_sender(click_log, "after-loop"), outcome_reader=lambda *a, **k: None, notifier=lambda *a, **k: None)["sent"] == 0
    assert appeal.send_appeal(conn, cfg, "sub-shared", sender=_make_fake_page_sender(click_log, "after-cli"))["ok"] is False
    conn.close()
    assert len(click_log.read_text(encoding="utf-8").splitlines()) == 1


# ---------------------------------------------------------------------------
# 4. 500 characters with emoji (UTF-16 surrogate pairs) and line breaks
# ---------------------------------------------------------------------------


def test_500_utf16_chars_with_emoji_and_line_breaks_boundary(tmp_path: Path) -> None:
    home = tmp_path / "emoji_500"
    home.mkdir()
    _write_yaml(home, mode="ask")
    conn = _seed_db(home)

    # 492 ASCII + 2 (fire emoji) + 1 (\r\n normalized to \n) + 2 (clapper emoji) + 1 (\n) + 2 ("ok") = 500 UTF-16 units
    exact_500 = ("a" * 492) + "🔥\r\n🎬\n" + "ok"
    assert appeal.draft_field_length(exact_500) == 500

    # 499 ASCII + 2 (fire emoji) = 501 UTF-16 units, even though Python len() is 500!
    over_501 = ("a" * 499) + "🔥"
    assert len(over_501) == 500
    assert appeal.draft_field_length(over_501) == 501

    _insert_appeal(conn, submission_id="sub-500-ok", state="needs_review", draft=exact_500)
    _insert_appeal(conn, submission_id="sub-501-emoji", state="needs_review", draft=over_501)
    conn.close()

    cfg = load_cfg(home)
    click_log = tmp_path / "clicks_emoji.log"

    # Exactly 500 UTF-16 units is allowed and passes real textarea verification
    show_ok = appbridge.verb_appeal_show(cfg, appeal_id="sub-500-ok")
    assert show_ok["ok"] is True
    assert show_ok["appeal"]["draft_len"] == 500
    assert show_ok["appeal"]["draft_max_chars"] == 500
    assert show_ok["appeal"]["can_send"] is True
    assert show_ok["appeal"]["send_block_reason"] is None

    res_ok = appbridge.verb_appeal_send(cfg, appeal_id="sub-500-ok", sender=_make_fake_page_sender(click_log, "ok500", maxlength=500))
    assert res_ok["ok"] is True, res_ok
    assert len(click_log.read_text(encoding="utf-8").splitlines()) == 1

    # 501 UTF-16 units (500 Python code points) is blocked in bridge AND in send_appeal with 0 clicks
    show_bad = appbridge.verb_appeal_show(cfg, appeal_id="sub-501-emoji")
    assert show_bad["ok"] is True
    assert show_bad["appeal"]["draft_len"] == 501
    assert show_bad["appeal"]["draft_max_chars"] == 500
    assert show_bad["appeal"]["can_send"] is False
    assert "500" in str(show_bad["appeal"]["send_block_reason"] or "")

    res_bad = appbridge.verb_appeal_send(cfg, appeal_id="sub-501-emoji", sender=_make_fake_page_sender(click_log, "bad501", maxlength=500))
    assert res_bad["ok"] is False
    conn = db.connect(cfg)
    direct_bad = appeal.send_appeal(conn, cfg, "sub-501-emoji", sender=_make_fake_page_sender(click_log, "direct501", maxlength=500))
    conn.close()
    assert direct_bad["ok"] is False
    assert len(click_log.read_text(encoding="utf-8").splitlines()) == 1


def test_post_upload_textarea_reset_stops_before_click(tmp_path: Path) -> None:
    home = tmp_path / "post_upload_reset"
    home.mkdir()
    _write_yaml(home, mode="ask")
    ev = home / "appeals" / "sub-reset"
    ev.mkdir(parents=True)
    pdf = ev / "studio.pdf"
    pdf.write_bytes(b"%PDF-1.4 content")
    conn = _seed_db(home)
    _insert_appeal(
        conn,
        submission_id="sub-reset",
        state="needs_review",
        files=[{"path": str(pdf), "kind": "studio_pdf"}],
    )
    conn.close()

    cfg = load_cfg(home)
    click_log = tmp_path / "clicks_reset.log"
    res = appbridge.verb_appeal_send(
        cfg,
        appeal_id="sub-reset",
        sender=_make_fake_page_sender(click_log, "reset", clear_on_upload=True),
    )
    assert res["ok"] is False
    assert not click_log.exists()


# ---------------------------------------------------------------------------
# 5. Mode off (including YAML 1.1 bare `off` and live reload in running loop)
# ---------------------------------------------------------------------------


def test_mode_off_blocks_bridge_cli_and_running_loop_without_restart(tmp_path: Path) -> None:
    home = tmp_path / "mode_off_live"
    home.mkdir()
    # Bare `mode: off` (YAML 1.1 would parse as False if naive safe_load is used)
    _write_yaml(home, mode="off", bare_mode=True)
    conn = _seed_db(home)
    _insert_appeal(conn, submission_id="sub-off", state="ready")
    conn.close()

    cfg = load_cfg(home)
    assert appeal.get_settings(cfg).mode == "off"

    listed = appbridge.verb_appeals_list(cfg)
    assert listed["ok"] is True
    assert listed["settings"]["mode"] == "off"
    item = listed["items"][0]
    assert item["can_send"] is False
    assert "off" in str(item["send_block_reason"] or "").lower()

    click_log = tmp_path / "clicks_off.log"
    assert appbridge.verb_appeal_send(cfg, appeal_id="sub-off", sender=_make_fake_page_sender(click_log, "b"))["ok"] is False
    conn = db.connect(cfg)
    assert appeal.send_appeal(conn, cfg, "sub-off", sender=_make_fake_page_sender(click_log, "c"))["ok"] is False
    stage = appeal.run_stage(conn, cfg, sender=_make_fake_page_sender(click_log, "l"), notifier=lambda *a, **k: None)
    assert stage["mode"] == "off"
    assert stage["sent"] == 0
    assert stage["discovered"] == 0
    conn.close()
    assert not click_log.exists()

    # Now start with mode=auto in memory (cfg loaded when mode=auto), flip YAML to off via bridge,
    # and verify the already-loaded `cfg` honors off immediately without restart.
    _write_yaml(home, mode="auto")
    running_cfg = load_cfg(home)
    assert appeal.get_settings(running_cfg).mode == "auto"

    set_res = appbridge.verb_appeals_settings_set(running_cfg, mode="off")
    assert set_res["ok"] is True
    assert set_res["settings"]["mode"] == "off"
    assert appeal.get_settings(running_cfg).mode == "off"

    conn = db.connect(running_cfg)
    stage2 = appeal.run_stage(conn, running_cfg, sender=_make_fake_page_sender(click_log, "l2"), notifier=lambda *a, **k: None)
    direct2 = appeal.send_appeal(conn, running_cfg, "sub-off", sender=_make_fake_page_sender(click_log, "c2"))
    conn.close()
    assert stage2["mode"] == "off"
    assert stage2["sent"] == 0
    assert direct2["ok"] is False
    assert not click_log.exists()


# ---------------------------------------------------------------------------
# 6. File too big (10 MB PDF/image, 50 MB video) and sixth file
# ---------------------------------------------------------------------------


def _make_sparse_file(path: Path, size_bytes: int, header: bytes = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        if header:
            fh.write(header)
        fh.truncate(size_bytes)
    return path


def test_oversized_file_blocks_send_and_allows_valid_video_size(tmp_path: Path) -> None:
    home = tmp_path / "big_files"
    home.mkdir()
    _write_yaml(home, mode="ask")
    ev_dir = home / "appeals" / "sub-big-pdf"
    big_pdf = _make_sparse_file(ev_dir / "huge.pdf", 10 * 1024 * 1024 + 1, b"%PDF-1.4")
    big_vid = _make_sparse_file(home / "appeals" / "sub-big-vid" / "huge.mp4", 50 * 1024 * 1024 + 1, b"\x00\x00\x00\x18ftypmp42")
    ok_vid = _make_sparse_file(home / "appeals" / "sub-ok-vid" / "normal.mp4", 12 * 1024 * 1024, b"\x00\x00\x00\x18ftypmp42")

    conn = _seed_db(home)
    _insert_appeal(conn, submission_id="sub-big-pdf", state="needs_review", files=[{"path": str(big_pdf), "kind": "studio_pdf"}])
    _insert_appeal(conn, submission_id="sub-big-vid", state="needs_review", files=[{"path": str(big_vid), "kind": "screen_recording"}])
    _insert_appeal(conn, submission_id="sub-ok-vid", state="needs_review", files=[{"path": str(ok_vid), "kind": "screen_recording"}])
    conn.close()

    cfg = load_cfg(home)
    click_log = tmp_path / "clicks_big.log"

    # >10 MB PDF blocked
    s_pdf = appbridge.verb_appeal_show(cfg, appeal_id="sub-big-pdf")["appeal"]
    assert s_pdf["can_send"] is False
    assert "10 MB" in str(s_pdf["file_problem"] or "")
    assert s_pdf["send_block_reason"] == s_pdf["file_problem"]
    assert appbridge.verb_appeal_send(cfg, appeal_id="sub-big-pdf", sender=_make_fake_page_sender(click_log, "pdf"))["ok"] is False

    conn = db.connect(cfg)
    assert appeal.send_appeal(conn, cfg, "sub-big-pdf", sender=_make_fake_page_sender(click_log, "pdf2"))["ok"] is False
    conn.close()

    # >50 MB MP4 blocked
    s_vid = appbridge.verb_appeal_show(cfg, appeal_id="sub-big-vid")["appeal"]
    assert s_vid["can_send"] is False
    assert "50 MB" in str(s_vid["file_problem"] or "")
    assert appbridge.verb_appeal_send(cfg, appeal_id="sub-big-vid", sender=_make_fake_page_sender(click_log, "vid"))["ok"] is False

    # 12 MB MP4 (<= 50 MB) allowed
    s_ok = appbridge.verb_appeal_show(cfg, appeal_id="sub-ok-vid")["appeal"]
    assert s_ok["can_send"] is True
    assert s_ok["file_problem"] is None
    assert len(s_ok["files"]) == 1
    assert not click_log.exists()


def test_sixth_file_blocks_send_and_caps_bridge_list(tmp_path: Path) -> None:
    home = tmp_path / "six_files"
    home.mkdir()
    _write_yaml(home, mode="ask")
    ev_dir = home / "appeals" / "sub-six"
    ev_dir.mkdir(parents=True)
    six: list[dict[str, Any]] = []
    for idx in range(1, 7):
        fp = ev_dir / f"shot{idx}.png"
        fp.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes([idx]) * 32)
        six.append({"path": str(fp), "kind": "screenshot"})

    conn = _seed_db(home)
    _insert_appeal(conn, submission_id="sub-six", state="needs_review", files=six)
    conn.close()

    cfg = load_cfg(home)
    click_log = tmp_path / "clicks_six.log"

    shown = appbridge.verb_appeal_show(cfg, appeal_id="sub-six")["appeal"]
    assert len(shown["files"]) == 5
    assert shown["can_send"] is False
    assert "5" in str(shown["file_problem"] or "")
    assert shown["send_block_reason"] == shown["file_problem"]

    assert appbridge.verb_appeal_send(cfg, appeal_id="sub-six", sender=_make_fake_page_sender(click_log, "six-b"))["ok"] is False
    conn = db.connect(cfg)
    direct = appeal.send_appeal(conn, cfg, "sub-six", sender=_make_fake_page_sender(click_log, "six-c"))
    conn.close()
    assert direct["ok"] is False
    assert not click_log.exists()


# ---------------------------------------------------------------------------
# 7. Long titles and last day boundary
# ---------------------------------------------------------------------------


def test_long_titles_and_last_day_boundary(tmp_path: Path) -> None:
    home = tmp_path / "titles_and_deadline"
    home.mkdir()
    _write_yaml(home, mode="ask")
    long_camp = "SehrLangerKampagnenTitelOhneLeerzeichen_" + ("日本語テスト" * 15)
    long_clip = "UnbrokenLongClipTitle_" + ("X" * 200) + "_🎬_Donaudampfschifffahrt"

    now = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)
    conn = _seed_db(home, campaign_title=long_camp)
    _insert_appeal(
        conn,
        submission_id="sub-lastday",
        state="needs_review",
        clip_title=long_clip,
        deadline_at=_iso(now + timedelta(hours=3)),
    )
    _insert_appeal(
        conn,
        submission_id="sub-expired-1s",
        state="needs_review",
        clip_title="Just Expired",
        deadline_at=_iso(now - timedelta(seconds=1)),
    )
    conn.close()

    cfg = load_cfg(home)
    listed = appbridge.verb_appeals_list(cfg, now=now)
    by_id = {it["submission_id"]: it for it in listed["items"]}

    last_day = by_id["sub-lastday"]
    assert last_day["clip_title"] == long_clip
    assert last_day["campaign_title"] == long_camp
    assert last_day["days_left"] == 1
    assert last_day["deadline_passed"] is False
    assert last_day["can_send"] is True

    expired = by_id["sub-expired-1s"]
    assert expired["days_left"] == 0
    assert expired["deadline_passed"] is True
    assert expired["can_send"] is False

    click_log = tmp_path / "clicks_dl.log"
    exp_res = appbridge.verb_appeal_send(cfg, appeal_id="sub-expired-1s", now=now, sender=_make_fake_page_sender(click_log, "exp"))
    assert exp_res["ok"] is False
    assert exp_res["code"] == "expired"
    assert not click_log.exists()
