"""Shared helpers for the App Hooks (AH1 to AH14) CLI test suites.

Written strictly from docs/INVARIANTS.md (App hooks, AB, EC, AD, DL, AP, J),
ux-contract.md, CONTRACT-NOTES.md, public data types, and existing test helpers.
Invokes `[sys.executable, "-m", "autoclip", "app", ...]` as a real OS process
against a real home directory and real SQLite database built by the bot's code.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

import abkit
from autoclip import config, db
from autoclip.types import Campaign, ClipRecord

TESTS_DIR = Path(__file__).resolve().parent
SRC_DIR = TESTS_DIR.parent / "src"
SITE_HOOK_DIR = TESTS_DIR / "app_hooks_site_hook"

EM_DASH = chr(0x2014)

PRIVATE_PATH_RE = re.compile(
    r"(?:/Users/[^/\s\"']+|/home/[^/\s\"']+|[A-Za-z]:\\Users\\[^\\\s\"']+)",
    re.IGNORECASE,
)

YAML_COMMENT_HEADER = "# Owner custom settings comment -- keep me intact\n"
YAML_COMMENT_INLINE = "  # Keep this pacing note\n"
UNRELATED_KEY_NAME = "owner_custom_note"
UNRELATED_KEY_VALUE = "keep-unrelated-yaml-key-v1"


def campaign_key(cid: str) -> str:
    """AD6 campaign key formula: 'c_' + first 16 hex digits of SHA-256(UTF-8 id)."""
    return "c_" + hashlib.sha256(cid.encode("utf-8")).hexdigest()[:16]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _resolve_tz(tz_name: str | None) -> timezone | ZoneInfo | None:
    if tz_name is None:
        return None
    low = tz_name.strip().lower()
    if low == "local":
        return None
    if low in ("utc", "z", "gmt"):
        return timezone.utc
    return ZoneInfo(tz_name)


def active_hours_including_now(
    tz_name: str | None = "UTC",
    *,
    now: datetime | None = None,
) -> str:
    """Return an HH:MM-HH:MM window in tz_name ('local'/None = machine zone, default UTC)
    guaranteed to include now at every minute of the day, including half-hour zones and near midnight."""
    ref = (now or now_utc()).astimezone(_resolve_tz(tz_name))
    cur_min = ref.hour * 60 + ref.minute
    if cur_min >= 22 * 60:
        return "21:00-00:00"
    if cur_min < 2 * 60:
        return "00:00-03:00"
    start_min = max(0, cur_min - 60)
    end_min = min(23 * 60 + 59, cur_min + 120)
    return f"{start_min // 60:02d}:{start_min % 60:02d}-{end_min // 60:02d}:{end_min % 60:02d}"


def active_hours_excluding_now(
    tz_name: str | None = "UTC",
    *,
    now: datetime | None = None,
) -> str:
    """Return a non-wrapping 1-hour HH:MM-HH:MM window in tz_name ('local'/None = machine zone, default UTC)
    guaranteed to exclude now at every minute of the day."""
    local_now = (now or now_utc()).astimezone(_resolve_tz(tz_name))
    if local_now.hour < 12:
        return "18:00-19:00"
    return "04:00-05:00"


def build_child_env(
    home: Path,
    *,
    fake_upload: bool = False,
    upload_events: Path | None = None,
    upload_delay_s: float = 0.0,
    upload_entered: Path | None = None,
    mark_unknown: bool = False,
    fake_adlabel: bool = False,
    adlabel_delay_s: float = 0.0,
    adlabel_started: Path | None = None,
    adlabel_events: Path | None = None,
    publikclip_home: Path | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    env["AUTOCLIP_HOME"] = str(home)
    env["AUTOCLIP_NO_SYNC"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["APP_HOOK_GUARD"] = "1"

    py_parts = [str(SITE_HOOK_DIR), str(SRC_DIR), str(TESTS_DIR)]
    prev_py = env.get("PYTHONPATH")
    if prev_py:
        py_parts.append(prev_py)
    env["PYTHONPATH"] = os.pathsep.join(py_parts)

    if fake_upload:
        env["APP_HOOK_FAKE_UPLOAD"] = "1"
    else:
        env.pop("APP_HOOK_FAKE_UPLOAD", None)

    if upload_events is not None:
        env["APP_HOOK_UPLOAD_EVENTS"] = str(upload_events)
    else:
        env.pop("APP_HOOK_UPLOAD_EVENTS", None)

    if upload_delay_s > 0:
        env["APP_HOOK_UPLOAD_DELAY_S"] = str(upload_delay_s)
    else:
        env.pop("APP_HOOK_UPLOAD_DELAY_S", None)

    if upload_entered is not None:
        env["APP_HOOK_UPLOAD_ENTERED_FILE"] = str(upload_entered)
    else:
        env.pop("APP_HOOK_UPLOAD_ENTERED_FILE", None)

    if mark_unknown:
        env["APP_HOOK_MARK_UNKNOWN"] = "1"
    else:
        env.pop("APP_HOOK_MARK_UNKNOWN", None)

    if fake_adlabel:
        env["APP_HOOK_FAKE_ADLABEL"] = "1"
    else:
        env.pop("APP_HOOK_FAKE_ADLABEL", None)

    if adlabel_delay_s > 0:
        env["APP_HOOK_ADLABEL_DELAY_S"] = str(adlabel_delay_s)
    else:
        env.pop("APP_HOOK_ADLABEL_DELAY_S", None)

    if adlabel_started is not None:
        env["APP_HOOK_ADLABEL_STARTED_FILE"] = str(adlabel_started)
    else:
        env.pop("APP_HOOK_ADLABEL_STARTED_FILE", None)

    if adlabel_events is not None:
        env["APP_HOOK_ADLABEL_EVENTS"] = str(adlabel_events)
    else:
        env.pop("APP_HOOK_ADLABEL_EVENTS", None)

    if publikclip_home is not None:
        env["PUBLIKCLIP_HOME"] = str(publikclip_home)
    else:
        env.pop("PUBLIKCLIP_HOME", None)

    if extra:
        env.update(extra)
    return env


def spawn_hook(
    home: Path,
    args: list[str],
    *,
    fake_upload: bool = False,
    upload_events: Path | None = None,
    upload_delay_s: float = 0.0,
    upload_entered: Path | None = None,
    mark_unknown: bool = False,
    fake_adlabel: bool = False,
    adlabel_delay_s: float = 0.0,
    adlabel_started: Path | None = None,
    adlabel_events: Path | None = None,
    publikclip_home: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.Popen[str]:
    env = build_child_env(
        home,
        fake_upload=fake_upload,
        upload_events=upload_events,
        upload_delay_s=upload_delay_s,
        upload_entered=upload_entered,
        mark_unknown=mark_unknown,
        fake_adlabel=fake_adlabel,
        adlabel_delay_s=adlabel_delay_s,
        adlabel_started=adlabel_started,
        adlabel_events=adlabel_events,
        publikclip_home=publikclip_home,
        extra=extra_env,
    )
    cmd = [sys.executable, "-m", "autoclip", "app", *args]
    return abkit.REAL_POPEN(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


def assert_single_json_contract(
    rc: int,
    stdout: str,
    stderr: str,
    *,
    cmd_desc: str = "",
) -> dict[str, Any]:
    assert rc == 0, f"{cmd_desc}: expected exit code 0, got {rc}; stdout={stdout!r} stderr={stderr!r}"
    payload = abkit.parse_single_json_line(stdout)
    assert isinstance(payload.get("ok"), bool), f"{cmd_desc}: 'ok' must be bool, got {payload!r}"
    if not payload["ok"]:
        code = payload.get("code")
        err = payload.get("error")
        assert isinstance(code, str) and code.strip(), f"{cmd_desc}: missing code in {payload!r}"
        assert isinstance(err, str) and err.strip(), f"{cmd_desc}: missing plain error in {payload!r}"
        assert EM_DASH not in err, f"{cmd_desc}: em dash found in error: {err!r}"
    return payload


def run_hook(
    home: Path,
    args: list[str],
    *,
    fake_upload: bool = False,
    upload_events: Path | None = None,
    upload_delay_s: float = 0.0,
    upload_entered: Path | None = None,
    mark_unknown: bool = False,
    fake_adlabel: bool = False,
    adlabel_delay_s: float = 0.0,
    adlabel_started: Path | None = None,
    adlabel_events: Path | None = None,
    publikclip_home: Path | None = None,
    extra_env: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    proc = spawn_hook(
        home,
        args,
        fake_upload=fake_upload,
        upload_events=upload_events,
        upload_delay_s=upload_delay_s,
        upload_entered=upload_entered,
        mark_unknown=mark_unknown,
        fake_adlabel=fake_adlabel,
        adlabel_delay_s=adlabel_delay_s,
        adlabel_started=adlabel_started,
        adlabel_events=adlabel_events,
        publikclip_home=publikclip_home,
        extra_env=extra_env,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise AssertionError(f"autoclip app {' '.join(args)} timed out after {timeout}s")
    return assert_single_json_contract(
        proc.returncode,
        stdout,
        stderr,
        cmd_desc=f"autoclip app {' '.join(args)}",
    )


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def snapshot_tree(root: Path) -> dict[str, tuple[str, str]]:
    """Deep non-following snapshot of a directory tree: rel_path -> (kind, digest_or_target)."""
    if not root.exists() and not root.is_symlink():
        return {}
    snap: dict[str, tuple[str, str]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        rel_dir = "." if base == root else base.relative_to(root).as_posix()
        snap[rel_dir] = ("dir", "")
        for d in list(dirnames):
            dp = base / d
            if dp.is_symlink():
                snap[dp.relative_to(root).as_posix()] = ("symlink", os.readlink(dp))
                dirnames.remove(d)
        for fn in filenames:
            fp = base / fn
            rel = fp.relative_to(root).as_posix()
            if fp.is_symlink():
                snap[rel] = ("symlink", os.readlink(fp))
            elif fp.is_file():
                try:
                    data = fp.read_bytes()
                    digest = hashlib.sha256(data).hexdigest()
                    snap[rel] = ("file", f"{len(data)}:{digest}")
                except OSError as exc:
                    snap[rel] = ("unreadable", str(exc))
    return snap


def assert_tree_unchanged(
    before: dict[str, tuple[str, str]],
    after: dict[str, tuple[str, str]],
    label: str,
) -> None:
    """Assert the whole home folder is unchanged, allowing only empty SQLite WAL mode=ro sidecars."""
    wal_sidecars = {"state.db-wal", "state.db-shm"}
    b_clean = {k: v for k, v in before.items() if k not in wal_sidecars}
    a_clean = {k: v for k, v in after.items() if k not in wal_sidecars}
    assert b_clean == a_clean, (
        f"{label}: home tree mutated!\n"
        f"  added: {sorted(set(a_clean) - set(b_clean))}\n"
        f"  removed: {sorted(set(b_clean) - set(a_clean))}\n"
        f"  changed: {sorted(k for k in (set(b_clean) & set(a_clean)) if b_clean[k] != a_clean[k])}"
    )
    if "state.db-wal" in after and "state.db-wal" not in before:
        size_s = after["state.db-wal"][1].split(":", 1)[0]
        assert size_s == "0", f"{label}: non-empty state.db-wal written ({after['state.db-wal']})"


@contextlib.contextmanager
def hold_db_write_lock(db_path: Path) -> Iterator[None]:
    """Hold a real SQLite BEGIN EXCLUSIVE lock in a separate OS process."""
    script = (
        "import sqlite3, sys, time\n"
        "conn = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=30.0)\n"
        "conn.execute('PRAGMA locking_mode=EXCLUSIVE')\n"
        "conn.execute('BEGIN EXCLUSIVE')\n"
        "conn.execute('CREATE TABLE IF NOT EXISTS _ah_lock_probe(x INT)')\n"
        "print('LOCKED', flush=True)\n"
        "time.sleep(60)\n"
    )
    child = abkit.REAL_POPEN(
        [sys.executable, "-c", script, str(db_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        line = child.stdout.readline().strip()
        if line != "LOCKED":
            err = child.stderr.read() if child.stderr else ""
            raise RuntimeError(f"hold_db_write_lock failed on {db_path}: line={line!r} err={err!r}")
        yield
    finally:
        try:
            if os.name == "nt":
                child.kill()
            else:
                abkit.REAL_OS_KILL(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.communicate()


@contextlib.contextmanager
def spawn_fake_owned_loop(home: Path) -> Iterator[subprocess.Popen[str]]:
    """Start a harmless sleeping process with real `python -m autoclip loop --home <home>` argv."""
    with abkit.spawn_standin_loop(home, write_pid=True) as child:
        yield child


def wait_for_file(path: Path, timeout_s: float = 60.0) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.exists():
            txt = path.read_text(encoding="utf-8").strip()
            if txt:
                return txt
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for marker file {path}")


def _pid_is_alive_windows(pid: int) -> bool:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED means process exists
    try:
        code = ctypes.c_ulong(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def wait_for_pid_exit(pid: int, timeout_s: float = 30.0, *, proc: subprocess.Popen | None = None) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return True
        if os.name == "nt":
            if not _pid_is_alive_windows(pid):
                return True
        else:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False
        time.sleep(0.05)
    return False


def walk_strings(obj: Any, prefix: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(obj, str):
        yield prefix, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from walk_strings(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk_strings(v, f"{prefix}[{i}]")


def assert_no_secrets_or_private_paths(
    payload: dict[str, Any],
    *,
    home: Path,
    secrets: list[str] | tuple[str, ...] = (),
    extra_private_roots: list[Path] | tuple[Path, ...] = (),
    label: str = "",
) -> None:
    private_roots = [str(home), str(home.resolve())]
    for root in extra_private_roots:
        private_roots.append(str(root))
        private_roots.append(str(root.resolve()))
    for path_key, text in walk_strings(payload):
        assert EM_DASH not in text, f"{label} ({path_key}): em dash found in {text!r}"
        for sec in secrets:
            assert sec not in text, f"{label} ({path_key}): leaked secret/cookie {sec!r} in {text!r}"
        assert not abkit.EMAIL_RE.search(text), f"{label} ({path_key}): leaked email in {text!r}"
        for root_s in private_roots:
            assert root_s not in text, f"{label} ({path_key}): leaked private path {root_s!r} in {text!r}"
        assert not PRIVATE_PATH_RE.search(text), (
            f"{label} ({path_key}): leaked private user path in {text!r}"
        )


def write_commented_accounts_yaml(
    home: Path,
    *,
    accounts: list[dict[str, Any]] | None = None,
    active_hours: str | None = None,
    paid_per_day: int = 2,
    min_gap_between_posts_min: int = 15,
    editable_max_gb: int = 20,
    profit_profile: str = "steady",
    profit_enabled: bool = True,
    appeals_mode: str = "ask",
    data_dir: str | None = None,
    publikclip_home: str | None = None,
    keep_editable: bool | None = None,
    include_nested_clips_cap: bool = False,
) -> Path:
    """Write a realistic commented accounts.yaml with unrelated keys."""
    home.mkdir(parents=True, exist_ok=True)
    hours = active_hours or active_hours_including_now()
    old_created = (now_utc() - timedelta(days=20)).replace(microsecond=0).isoformat()
    warmup_created = (now_utc() - timedelta(days=2)).replace(microsecond=0).isoformat()

    if accounts is None:
        accounts = [
            {
                "id": "ig1",
                "platform": "instagram",
                "handle": "alpha_ig",
                "niche": "podcasts",
                "active": True,
                "posting": True,
                "created_at": old_created,
            },
            {
                "id": "yt1",
                "platform": "youtube",
                "handle": "alpha_yt",
                "channel_id": "UC1234567890123456789012",
                "niche": "podcasts",
                "active": True,
                "posting": True,
                "created_at": old_created,
            },
            {
                "id": "ig_warm",
                "platform": "instagram",
                "handle": "warm_ig",
                "niche": "podcasts",
                "active": True,
                "posting": True,
                "created_at": warmup_created,
            },
            {
                "id": "ig_off",
                "platform": "instagram",
                "handle": "off_ig",
                "niche": "podcasts",
                "active": True,
                "posting": False,
                "created_at": old_created,
            },
            {
                "id": "ig_inactive",
                "platform": "instagram",
                "handle": "inactive_ig",
                "niche": "podcasts",
                "active": False,
                "posting": True,
                "created_at": old_created,
            },
        ]

    def _yq(val: Any) -> str:
        # JSON double-quoted strings are valid YAML scalars and escape backslashes cleanly on Windows.
        return json.dumps(str(val), ensure_ascii=False)

    lines = [
        YAML_COMMENT_HEADER.rstrip("\n"),
        f"{UNRELATED_KEY_NAME}: {UNRELATED_KEY_VALUE}",
        "settings:",
        YAML_COMMENT_INLINE.rstrip("\n"),
        f"  active_hours: {_yq(hours)}",
        f"  paid_per_day: {paid_per_day}",
        f"  min_gap_between_posts_min: {min_gap_between_posts_min}",
        f"  editable_max_gb: {editable_max_gb}",
        '  pacing_timezone: "America/New_York"',
        "  custom_nested_keep: preserve-me-42",
        "  profit:",
        f"    enabled: {'true' if profit_enabled else 'false'}",
        f"    profile: {_yq(profit_profile)}",
        "  appeals:",
        f"    mode: {_yq(appeals_mode)}",
    ]
    if data_dir is not None:
        lines.append(f"  data_dir: {_yq(data_dir)}")
    if publikclip_home is not None:
        lines.append(f"  publikclip_home: {_yq(publikclip_home)}")
    if include_nested_clips_cap or keep_editable is not None:
        lines.append("  clips:")
        if include_nested_clips_cap:
            lines.append(f"    editable_max_gb: {editable_max_gb}")
            lines.append("    extra_clip_setting: keep-me")
        if keep_editable is not None:
            lines.append(f"    keep_editable: {'true' if keep_editable else 'false'}")

    lines.append("# Account roster comment")
    lines.append("accounts:")
    for acct in accounts:
        lines.append(f"  - id: {_yq(acct['id'])}")
        for k, v in acct.items():
            if k == "id":
                continue
            if isinstance(v, bool):
                lines.append(f"    {k}: {'true' if v else 'false'}")
            elif isinstance(v, (int, float)):
                lines.append(f"    {k}: {v}")
            else:
                lines.append(f"    {k}: {_yq(v)}")

    yaml_path = home / "accounts.yaml"
    yaml_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return yaml_path


def make_dummy_mp4(path: Path, size_bytes: int = 2048) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    body = b"\x00" * max(0, size_bytes - len(header))
    path.write_bytes(header + body)
    return path


def seed_campaign(
    conn: sqlite3.Connection,
    *,
    cid: str,
    source: str = "contentrewards",
    title: str = "Alpha Podcast Campaign",
    status: str = "joined",
    platforms: list[str] | None = None,
    cpm: float = 2.5,
    min_views: int = 1000,
    max_payout: float = 50.0,
    budget_total: float = 5000.0,
    budget_spent: float = 1000.0,
    requires_pre_approval: bool = False,
    intake_open: bool | None = True,
    brief_text: str = "Clip great moments from our podcast.",
    required_tags: list[str] | None = None,
    required_mentions: list[str] | None = None,
) -> Campaign:
    plats = platforms or ["instagram", "youtube"]
    url_host = {
        "contentrewards": "https://contentrewards.com/c/",
        "clipster": "https://clipster.com/campaigns/",
        "vyro": "https://vyro.com/campaigns/",
    }.get(source, "https://contentrewards.com/c/")
    camp = Campaign(
        id=cid,
        source=source,
        url=f"{url_host}{cid}",
        title=title,
        platforms=plats,
        cpm_by_platform={p: cpm for p in plats},
        min_views=min_views,
        max_payout_per_clip=max_payout,
        budget_total=budget_total,
        budget_spent=budget_spent,
        brief_text=brief_text,
        required_tags=required_tags or [],
        required_mentions=required_mentions or [],
        status=status,
        requires_pre_approval=requires_pre_approval,
        intake_open=intake_open,
        fetched_at=now_utc().isoformat(),
        score=75.0,
    )
    conn.execute(
        "INSERT OR REPLACE INTO campaigns(id, source, url, json, score, status, fetched_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (cid, source, camp.url, camp.to_json(), camp.score, status, camp.fetched_at),
    )
    if source == "contentrewards" and status == "joined":
        try:
            from autoclip import memberrules

            memberrules.store(conn, cid, brief_text or "Standard clipping guidelines.", now_utc())
        except Exception:
            pass
    conn.commit()
    return camp


def seed_clip(
    conn: sqlite3.Connection,
    home: Path,
    *,
    clip_id: str,
    campaign_id: str,
    platform: str = "instagram",
    status: str = "ready",
    title: str = "Why founders quit early",
    caption_text: str = "He quit a six figure job for this one idea #Ad",
    hashtags: list[str] | None = None,
    path: Path | None = None,
    src_path: Path | None = None,
    source_sha: str | None = None,
    clip_size_bytes: int = 2048,
    src_size_bytes: int = 1024,
    job_id: str | None = None,
    clip_index: int | None = None,
    duration_s: float = 32.0,
) -> Path:
    clip_path = path or (home / "clips" / f"{clip_id}.mp4")
    make_dummy_mp4(clip_path, size_bytes=clip_size_bytes)
    sha = source_sha or hashlib.sha256(f"src-{clip_id}".encode("utf-8")).hexdigest()[:32]
    resolved_src = src_path or (home / "sources" / f"{campaign_id}_{clip_id}.mp4")
    if not resolved_src.exists():
        make_dummy_mp4(resolved_src, size_bytes=src_size_bytes)
    conn.execute(
        "INSERT OR IGNORE INTO sources(sha256, campaign_id, path, created_at) VALUES (?,?,?,?)",
        (sha, campaign_id, str(resolved_src), now_utc().isoformat()),
    )
    rec = ClipRecord(
        id=clip_id,
        campaign_id=campaign_id,
        source_sha256=sha,
        path=str(clip_path),
        duration_s=duration_s,
        score=82.0,
        best_platform=platform,
        caption_text=caption_text,
        hashtags=hashtags if hashtags is not None else ["#podcast", "#founder"],
        title=title,
        originality=["context_card"],
        caption_preset="bold",
        card_style="a",
        phash=f"ph-{clip_id}",
        job_id=job_id,
        clip_index=clip_index,
    )
    created_ts = now_utc().isoformat()
    conn.execute(
        "INSERT OR REPLACE INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at, job_id, clip_index) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (clip_id, campaign_id, sha, str(clip_path), rec.to_json(), rec.score, status, created_ts, job_id, clip_index),
    )
    conn.commit()
    return clip_path


def seed_post(
    conn: sqlite3.Connection,
    *,
    clip_id: str,
    account_id: str,
    platform: str = "instagram",
    status: str = "published",
    post_url: str | None = None,
    posted_at: str | None = None,
    idempotency_key: str | None = None,
    verified_public: int = 1,
    short_confirmed: int = 1,
) -> int:
    key = idempotency_key or f"ik-{clip_id}-{account_id}-{platform}"
    url = post_url
    if url is None and status == "published":
        url = (
            f"https://www.instagram.com/reel/{clip_id}/"
            if platform == "instagram"
            else f"https://www.youtube.com/shorts/{clip_id}"
        )
    ts = posted_at or now_utc().isoformat()
    cur = conn.execute(
        "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id, "
        "verified_public, short_confirmed, evidence_dir, error, posted_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (clip_id, account_id, platform, key, status, url, clip_id, verified_public, short_confirmed, None, None, ts),
    )
    conn.commit()
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def seed_appeal(
    conn: sqlite3.Connection,
    *,
    submission_id: str,
    campaign_id: str = "cr-joined-1",
    account_id: str = "ig1",
    platform: str = "instagram",
    state: str = "pending_evidence",
    draft: str = "Initial draft text for review.",
    send_attempted_at: str | None = None,
    sent_at: str | None = None,
) -> None:
    ts = now_utc().isoformat()
    conn.execute(
        "INSERT OR REPLACE INTO appeals("
        "submission_id, cr_submission_id, post_id, campaign_id, account_id, platform, "
        "clip_title, rejection_note, category, rejected_at, deadline_at, state, draft, "
        "send_attempted_at, sent_at, created_at, updated_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            submission_id,
            f"cr-{submission_id}",
            1,
            campaign_id,
            account_id,
            platform,
            "Sample clip title",
            "Botting suspected",
            "botting",
            ts,
            (now_utc() + timedelta(days=5)).isoformat(),
            state,
            draft,
            send_attempted_at,
            sent_at,
            ts,
            ts,
        ),
    )
    conn.commit()


def seed_real_home(
    home: Path,
    *,
    active_hours: str | None = None,
    paid_per_day: int = 2,
    min_gap_between_posts_min: int = 15,
    editable_max_gb: int = 20,
    data_dir: str | None = None,
    publikclip_home: str | None = None,
    keep_editable: bool | None = None,
    include_nested_clips_cap: bool = False,
) -> tuple[Any, sqlite3.Connection]:
    """Create a real home directory and real state.db using the bot's own config/db code."""
    write_commented_accounts_yaml(
        home,
        active_hours=active_hours,
        paid_per_day=paid_per_day,
        min_gap_between_posts_min=min_gap_between_posts_min,
        editable_max_gb=editable_max_gb,
        data_dir=data_dir,
        publikclip_home=publikclip_home,
        keep_editable=keep_editable,
        include_nested_clips_cap=include_nested_clips_cap,
    )
    cfg = config.load(home)
    conn = db.connect(cfg)
    # Mark ig1 and yt1 as checked/connected via standard appbridge check kv so posting/status is clean.
    check_ts = now_utc().isoformat()
    for aid, handle in (("ig1", "alpha_ig"), ("yt1", "alpha_yt"), ("ig_warm", "warm_ig")):
        conn.execute(
            "INSERT OR REPLACE INTO kv(key, value) VALUES (?,?)",
            (f"appbridge:acct_check:{aid}", json.dumps({"ok": True, "handle": handle, "checked_at": check_ts})),
        )
    conn.commit()
    return cfg, conn
