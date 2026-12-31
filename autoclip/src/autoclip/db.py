"""SQLite state (INTERFACES.md). WAL, schema created on connect."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import BLOCKING_EVENTS, Config, iso
from .types import Campaign, ClipRecord, Source, Submission

SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns(
  id TEXT PRIMARY KEY, source TEXT, url TEXT, json TEXT, score REAL DEFAULT 0,
  status TEXT DEFAULT 'open', fetched_at TEXT);
CREATE TABLE IF NOT EXISTS sources(
  sha256 TEXT PRIMARY KEY, campaign_id TEXT, path TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS clips(
  id TEXT PRIMARY KEY, campaign_id TEXT, source_sha256 TEXT, path TEXT, json TEXT,
  score REAL DEFAULT 0, status TEXT DEFAULT 'ready', created_at TEXT,
  job_id TEXT, clip_index INTEGER);
CREATE TABLE IF NOT EXISTS clip_reviews(
  clip_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, expires_at TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'waiting', fingerprint TEXT, file_sha256 TEXT,
  note TEXT NOT NULL DEFAULT '', skipped_at TEXT, post_url TEXT, posted_at TEXT);
CREATE INDEX IF NOT EXISTS clip_reviews_account ON clip_reviews(account_id, state);
CREATE TABLE IF NOT EXISTS posts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, clip_id TEXT, account_id TEXT, platform TEXT,
  idempotency_key TEXT UNIQUE, status TEXT, post_url TEXT, post_id TEXT,
  verified_public INTEGER DEFAULT 0, short_confirmed INTEGER DEFAULT 0,
  evidence_dir TEXT, error TEXT, posted_at TEXT, like_fx_timing TEXT);
CREATE TABLE IF NOT EXISTS submissions(
  id TEXT PRIMARY KEY, post_id INTEGER UNIQUE, campaign_id TEXT, status TEXT,
  marketplace_ref TEXT, submitted_at TEXT, paid_usd REAL DEFAULT 0,
  cr_status TEXT, cr_submission_id TEXT, cr_views INTEGER, views_to_min INTEGER,
  accrued_gross_usd REAL DEFAULT 0, accrued_net_usd REAL DEFAULT 0,
  payout_status TEXT, payout_complete_at TEXT, rejection_note TEXT,
  cr_reviewed_at TEXT, cr_likes INTEGER, cr_comments INTEGER);
CREATE TABLE IF NOT EXISTS appeals(
  submission_id TEXT PRIMARY KEY,
  cr_submission_id TEXT,
  post_id INTEGER,
  campaign_id TEXT,
  account_id TEXT,
  platform TEXT,
  clip_title TEXT,
  rejection_note TEXT,
  category TEXT,
  rejected_at TEXT,
  deadline_at TEXT,
  org_verified INTEGER,
  reviewer TEXT,
  case_id TEXT,
  phase TEXT,
  state TEXT NOT NULL DEFAULT 'pending_evidence',
  verdict TEXT,
  reasons_json TEXT,
  next_time TEXT,
  draft TEXT,
  draft_revision INTEGER NOT NULL DEFAULT 0,
  attempted_draft TEXT,
  evidence_dir TEXT,
  pictures_json TEXT,
  files_json TEXT,
  feedback_json TEXT,
  proof_json TEXT,
  evidence_tries INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  organic_proven INTEGER NOT NULL DEFAULT 0,
  notified_at TEXT,
  send_claimed INTEGER NOT NULL DEFAULT 0,
  send_attempted_at TEXT,
  sent_at TEXT,
  outcome TEXT,
  outcome_reason TEXT,
  outcome_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_appeals_state ON appeals(state);
CREATE INDEX IF NOT EXISTS idx_appeals_campaign ON appeals(campaign_id, outcome);
CREATE TABLE IF NOT EXISTS rejection_feedback(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id TEXT UNIQUE NOT NULL,
  campaign_id TEXT,
  account_id TEXT,
  platform TEXT,
  category TEXT NOT NULL,
  action TEXT NOT NULL,
  detail TEXT NOT NULL,
  applied_at TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1);
CREATE INDEX IF NOT EXISTS idx_rejection_feedback_camp ON rejection_feedback(campaign_id, active);
CREATE TABLE IF NOT EXISTS metrics(
  post_id INTEGER, ts TEXT, views INTEGER, likes INTEGER, comments INTEGER, source TEXT);
CREATE TABLE IF NOT EXISTS account_events(
  account_id TEXT, ts TEXT, kind TEXT, detail TEXT);
-- warm-up clips (autoclip.warmup, PS5 to PS9): one row per clip, whose clips.campaign_id is ''. A post of such a clip
-- is a warm-up; every other post is paid. The row is the permission record.
CREATE TABLE IF NOT EXISTS warmups(
  clip_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, item_key TEXT NOT NULL, person TEXT NOT NULL,
  source_url TEXT NOT NULL, moment_json TEXT NOT NULL, permission_url TEXT NOT NULL, permission_quote TEXT NOT NULL,
  why TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS bot_jobs(
  job_id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_metrics_post ON metrics(post_id, ts);
CREATE INDEX IF NOT EXISTS idx_posts_account ON posts(account_id, posted_at);
CREATE INDEX IF NOT EXISTS idx_events_account ON account_events(account_id, ts);

-- research module (docs/RESEARCH.md section 5): additive tables, nothing existing changes
CREATE TABLE IF NOT EXISTS research_suggestions(
  id TEXT PRIMARY KEY,
  campaign_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('source','reference')),
  source_url TEXT NOT NULL,
  platform TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  channel_name TEXT NOT NULL DEFAULT '',
  channel_id TEXT NOT NULL DEFAULT '',
  thumbnail TEXT NOT NULL DEFAULT '',
  score REAL NOT NULL,
  reason TEXT NOT NULL,
  moments_json TEXT NOT NULL DEFAULT '[]',
  metrics_json TEXT NOT NULL DEFAULT '{}',
  related_source_url TEXT,
  status TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new','queued','used','dismissed','expired')),
  stale INTEGER NOT NULL DEFAULT 0,
  run_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(campaign_id, kind, source_url));
CREATE INDEX IF NOT EXISTS idx_rs_campaign ON research_suggestions(campaign_id, kind, status, score);
CREATE TABLE IF NOT EXISTS research_cache(
  key TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  ttl_s INTEGER NOT NULL,
  payload_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS research_snapshots(
  url TEXT NOT NULL, observed_at TEXT NOT NULL, views INTEGER NOT NULL,
  PRIMARY KEY(url, observed_at));
CREATE TABLE IF NOT EXISTS research_runs(
  id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
  status TEXT NOT NULL,
  stats_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS source_origin(
  sha256 TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, video_url TEXT NOT NULL,
  suggestion_id TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS marketplace_connections(
  marketplace TEXT PRIMARY KEY,
  profile_dir TEXT NOT NULL,
  status TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  last_checked_at TEXT, last_connected_at TEXT, created_at TEXT NOT NULL);

-- self-improving layer (docs/SELF_IMPROVE.md 3.8 and 4.8)
CREATE TABLE IF NOT EXISTS learn_obs(
  post_id INTEGER PRIMARY KEY,
  posted_at TEXT NOT NULL,
  account_id TEXT, platform TEXT, campaign_id TEXT,
  campaign_group TEXT, length_bucket TEXT, hook_archetype TEXT, caption_preset TEXT, hour_block TEXT,
  value_usd REAL NOT NULL,
  reward REAL NOT NULL,
  blocked_after INTEGER NOT NULL DEFAULT 0,
  final INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS learn_arms(
  dimension TEXT NOT NULL, arm TEXT NOT NULL,
  n INTEGER NOT NULL,
  reward_mean REAL, value_mean_usd REAL,
  alpha REAL, beta REAL, p_best REAL, share REAL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(dimension, arm));
CREATE TABLE IF NOT EXISTS learn_policy(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS learn_changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  dimension TEXT NOT NULL,
  subject TEXT,
  old_value TEXT, new_value TEXT,
  n_obs INTEGER,
  line TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_learn_changes_ts ON learn_changes(ts);
CREATE TABLE IF NOT EXISTS fix_signatures(
  sig TEXT PRIMARY KEY,
  stage TEXT NOT NULL, lane TEXT NOT NULL,
  error_type TEXT, error_norm TEXT, top_frame TEXT,
  classification TEXT NOT NULL,
  repo TEXT,
  status TEXT NOT NULL DEFAULT 'open',
  count INTEGER NOT NULL DEFAULT 0,
  cycle INTEGER NOT NULL DEFAULT 1,
  first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
  muted_at TEXT, bundle_id TEXT, note TEXT);
CREATE INDEX IF NOT EXISTS idx_fix_sig_lane ON fix_signatures(lane, status);
CREATE TABLE IF NOT EXISTS fix_bundles(
  id TEXT PRIMARY KEY,
  sig TEXT NOT NULL, stage TEXT NOT NULL,
  path TEXT NOT NULL,
  created_at TEXT NOT NULL, attempt INTEGER NOT NULL, git_sha TEXT);
CREATE TABLE IF NOT EXISTS fix_attempts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sig TEXT NOT NULL, cycle INTEGER NOT NULL, bundle_id TEXT,
  repo TEXT NOT NULL, branch TEXT NOT NULL,
  base_sha TEXT, head_sha TEXT,
  agent TEXT,
  started_at TEXT NOT NULL, finished_at TEXT,
  status TEXT NOT NULL,
  tests_passed INTEGER, tests_summary TEXT,
  diff_stat TEXT, violations TEXT,
  pushed INTEGER NOT NULL DEFAULT 0, log_path TEXT);
CREATE TABLE IF NOT EXISTS fix_promotions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sig TEXT NOT NULL, attempt_id INTEGER NOT NULL,
  repo TEXT NOT NULL, base_branch TEXT NOT NULL,
  merged_sha TEXT NOT NULL, pushed INTEGER NOT NULL DEFAULT 0,
  promoted_at TEXT NOT NULL,
  picked_up_at TEXT, picked_up_sha TEXT, verified_at TEXT);

-- campaign profit engine (docs/PROFIT.md)
CREATE TABLE IF NOT EXISTS market_snapshots(
  campaign_id TEXT NOT NULL, day TEXT NOT NULL, at TEXT NOT NULL, json TEXT NOT NULL,
  PRIMARY KEY(campaign_id, day));
CREATE TABLE IF NOT EXISTS profit_scores(
  campaign_id TEXT PRIMARY KEY, platform TEXT NOT NULL, account_id TEXT NOT NULL,
  usd REAL NOT NULL, value REAL NOT NULL, p_paid REAL NOT NULL, paid_usd REAL NOT NULL,
  typical_views REAL NOT NULL, need REAL NOT NULL, measured INTEGER NOT NULL,
  profile TEXT NOT NULL, updated_at TEXT NOT NULL);

-- post quality loop (docs/POST_QUALITY.md): one row per Studio read of a post; a number not read is NULL
CREATE TABLE IF NOT EXISTS post_quality(
  post_id INTEGER NOT NULL, read_at TEXT NOT NULL, age_h REAL, shown INTEGER, stayed_pct REAL,
  avg_view_s REAL, avg_viewed_pct REAL, curve_json TEXT, source TEXT, error TEXT, views INTEGER,
  PRIMARY KEY(post_id, read_at));
"""


# WHERE term for queries over `posts p`: leaves warm-ups out of earnings and learning
NOT_WARMUP = "NOT EXISTS (SELECT 1 FROM warmups w WHERE w.clip_id=p.clip_id)"


def connect(cfg: Config, *, timeout_s: float = 30.0) -> sqlite3.Connection:
    cfg.home.mkdir(parents=True, exist_ok=True)
    t_s = max(0.1, float(timeout_s))
    conn = sqlite3.connect(str(cfg.db_path), timeout=t_s)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={int(t_s * 1000)}")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.executescript(SCHEMA)
        _migrate_submissions_columns(conn)
        _migrate_clips_columns(conn)
        _migrate_post_quality_columns(conn)
        conn.execute("BEGIN IMMEDIATE")
        _migrate_appeals_columns(conn)
        _migrate_posts_columns(conn)
        _migrate_status_vocabulary(conn)
        migrate_submission_thresholds(conn)
        conn.commit()
    except BaseException:
        conn.close()
        raise
    return conn


_SUBMISSION_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("cr_status", "TEXT"),
    ("cr_submission_id", "TEXT"),
    ("cr_views", "INTEGER"),
    ("views_to_min", "INTEGER"),
    ("accrued_gross_usd", "REAL DEFAULT 0"),
    ("accrued_net_usd", "REAL DEFAULT 0"),
    ("payout_status", "TEXT"),
    ("payout_complete_at", "TEXT"),
    ("rejection_note", "TEXT"),
    ("cr_reviewed_at", "TEXT"),
    ("cr_likes", "INTEGER"),
    ("cr_comments", "INTEGER"),
)

_APPEAL_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("reviewer", "TEXT"),
    ("case_id", "TEXT"),
    ("files_json", "TEXT"),
    ("feedback_json", "TEXT"),
    ("proof_json", "TEXT"),
    ("evidence_tries", "INTEGER NOT NULL DEFAULT 0"),
    ("last_error", "TEXT"),
    ("organic_proven", "INTEGER NOT NULL DEFAULT 0"),
    ("send_claimed", "INTEGER NOT NULL DEFAULT 0"),
    ("draft_revision", "INTEGER NOT NULL DEFAULT 0"),
    ("attempted_draft", "TEXT"),
    ("phase", "TEXT"),
)


def _migrate_submissions_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add live ContentRewards sync columns to existing submissions tables."""
    existing = {str(r["name"]) for r in conn.execute("PRAGMA table_info(submissions)").fetchall()}
    for col, spec in _SUBMISSION_MIGRATIONS:
        if col not in existing:
            conn.execute(f"ALTER TABLE submissions ADD COLUMN {col} {spec}")


def migrate_submission_thresholds(conn: sqlite3.Connection) -> None:
    """Convert legacy marketplace remainders in the caller's transaction."""
    key = "submission_thresholds:total"
    if kv_get(conn, key) is not None:
        return
    conn.execute(
        """UPDATE submissions AS s
           SET views_to_min = CASE
               WHEN typeof(s.views_to_min) = 'integer' AND s.views_to_min > 0
                AND typeof(s.cr_views) = 'integer' AND s.cr_views >= 0
               THEN s.cr_views + s.views_to_min END
           WHERE s.views_to_min IS NOT NULL AND (
             lower(s.campaign_id) LIKE 'vyro-%' OR lower(s.campaign_id) LIKE 'clipster-%'
             OR lower(s.marketplace_ref) LIKE 'vyro:%' OR lower(s.marketplace_ref) LIKE 'clipster:%'
             OR EXISTS (SELECT 1 FROM campaigns c WHERE c.id = s.campaign_id
                        AND lower(trim(c.source)) IN ('vyro', 'clipster'))
           )"""
    )
    kv_set(conn, key, "1", commit=False)


_CLIPS_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("job_id", "TEXT"),
    ("clip_index", "INTEGER"),
)


def _migrate_post_quality_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add the Reach views to a post_quality table made before it had them."""
    if "views" not in {str(r["name"]) for r in conn.execute("PRAGMA table_info(post_quality)").fetchall()}:
        conn.execute("ALTER TABLE post_quality ADD COLUMN views INTEGER")


def _migrate_clips_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add publikclip job link columns to existing clips tables."""
    existing = {str(r["name"]) for r in conn.execute("PRAGMA table_info(clips)").fetchall()}
    for col, spec in _CLIPS_MIGRATIONS:
        if col not in existing:
            conn.execute(f"ALTER TABLE clips ADD COLUMN {col} {spec}")


_POSTS_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("like_fx_timing", "TEXT"),
)


def _migrate_posts_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add like-reminder trial tracking columns to existing posts tables."""
    existing = {str(r["name"]) for r in conn.execute("PRAGMA table_info(posts)").fetchall()}
    for col, spec in _POSTS_MIGRATIONS:
        if col not in existing:
            conn.execute(f"ALTER TABLE posts ADD COLUMN {col} {spec}")


def _migrate_appeals_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add appeal tracking columns to existing appeals tables."""
    existing = {str(r["name"]) for r in conn.execute("PRAGMA table_info(appeals)").fetchall()}
    if not existing:
        return
    for col, spec in _APPEAL_MIGRATIONS:
        if col not in existing:
            conn.execute(f"ALTER TABLE appeals ADD COLUMN {col} {spec}")


def _migrate_status_vocabulary(conn: sqlite3.Connection) -> None:
    """Map statuses from earlier builds onto the shared vocabulary (types.CAMPAIGN_STATUSES, CLIP_STATUSES)."""
    conn.execute("UPDATE campaigns SET status='open' WHERE status IS NULL OR status IN ('new','fetched','clipping')")
    conn.execute("UPDATE campaigns SET status='done' WHERE status IN ('dropped','ended','expired','rejected')")
    conn.execute("UPDATE clips SET status='excluded' WHERE status='rejected'")


# ---- key/value scratch state -------------------------------------------------

def kv_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(conn: sqlite3.Connection, key: str, value: Any, commit: bool = True) -> None:
    conn.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))
    if commit:
        conn.commit()


def kv_time(conn: sqlite3.Connection, key: str) -> datetime | None:
    v = kv_get(conn, key)
    if not v:
        return None
    try:
        return datetime.fromisoformat(v)
    except ValueError:
        return None


SOUND_FLAG_DAYS = 7  # a campaign that refused clips without its approved sound is retried after this long


def sound_flag_live(conn: sqlite3.Connection, campaign_id: str, now: datetime | None = None) -> bool:
    """True while kv `requires_sound:<campaign_id>` (the time the site refused a clip for lack of the campaign's
    approved sound) is younger than SOUND_FLAG_DAYS. After that the campaign is tried again."""
    seen = kv_time(conn, f"requires_sound:{campaign_id}")
    if seen is None:
        return False
    now = now or datetime.now(timezone.utc)
    seen = seen if seen.tzinfo else seen.replace(tzinfo=timezone.utc)
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return now - seen < timedelta(days=SOUND_FLAG_DAYS)


def flag_requires_sound(conn: sqlite3.Connection, cfg: Any, campaign_id: str, title: str = "", **fields: Any) -> None:
    """Stamp kv requires_sound:<id> with now (the 7 day clock restarts) and tell the owner once per campaign."""
    from .config import log_event

    kv_set(conn, f"requires_sound:{campaign_id}", iso())
    if kv_get(conn, f"notified:requires_sound:{campaign_id}") is None:  # one owner notice per campaign
        kv_set(conn, f"notified:requires_sound:{campaign_id}", "1")
        log_event(cfg, "submit", "warn", f"{title or campaign_id}: the site refuses clips without one of the campaign's "
                  "approved sounds; this bot cannot attach a sound yet, so its posts will not earn",
                  campaign_id=campaign_id, notify_owner=True, **fields)


CONNECT_FLAG_HOURS = 12  # an account Content Rewards refused as "not connected" is left alone this long, then probed once
CONNECT_FLAG_PREFIX = "cr_connect_needed:"
CLIP_HOLD_PREFIX = "clip_hold:"
ACCOUNT_CHECK_PREFIX = "appbridge:acct_check:"
POST_NEXT_PREFIX = "post_next:"
POST_RESERVED_PREFIX = "post_reserved:"
CLIP_QUEUE_PREFIX = "clip_queue:"
HOLD_NEW_KEY = "hold_new_clips"  # the reason every new clip is held with; missing or empty = off




def clip_reservation(conn: sqlite3.Connection, clip_id: str) -> str | None:
    """Account id, None for any account, or an empty string for conflicting legacy choices."""
    stored = kv_get(conn, f"{POST_RESERVED_PREFIX}{clip_id}")
    if stored is not None:
        return None if stored == "*" else stored
    legacy = [
        row["key"][len(POST_NEXT_PREFIX):]
        for row in conn.execute("SELECT key FROM kv WHERE key GLOB 'post_next:*' AND value=?", (clip_id,))
        if row["key"] != f"{POST_NEXT_PREFIX}*"
    ]
    if legacy:
        return legacy[0] if len(legacy) == 1 else ""
    try:
        queued = json.loads(kv_get(conn, f"{CLIP_QUEUE_PREFIX}{clip_id}") or "null")
    except ValueError:
        return None
    account = queued.get("account") if isinstance(queued, dict) else None
    return account if isinstance(account, str) and account else None


def preserve_clip_reservation(conn: sqlite3.Connection, clip_id: str) -> None:
    if (reserved := clip_reservation(conn, clip_id)) is not None:
        kv_set(conn, f"{POST_RESERVED_PREFIX}{clip_id}", reserved, commit=False)


def clip_reserved_for(conn: sqlite3.Connection, clip_id: str, account_id: str) -> bool:
    return clip_reservation(conn, clip_id) in (None, account_id)


def clip_upload_can_be_held(conn: sqlite3.Connection, clip_id: str) -> bool:
    """A claimed clip may be held only while its single live post is still before the click gate."""
    rows = conn.execute(
        "SELECT status, posted_at FROM posts WHERE clip_id=? "
        "AND (status IS NULL OR status NOT IN ('failed_safe', 'failed'))",
        (clip_id,),
    ).fetchall()
    return len(rows) == 1 and rows[0]["status"] == "pending" and not rows[0]["posted_at"]


def instagram_identity_key(account_id: str, handle: str) -> str:
    return f"instagram_user_id:{account_id}:{handle.strip().lstrip('@').lower()}"


def account_check_record(conn: sqlite3.Connection, account_id: str) -> dict[str, Any] | None:
    """Stored app-bridge account check record for `account_id`, or None when absent or unreadable. Read only."""
    raw = kv_get(conn, f"{ACCOUNT_CHECK_PREFIX}{account_id}")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def account_wrong_account(conn: sqlite3.Connection, account_id: str) -> bool:
    """True iff the latest stored check recorded a different signed-in account for `account_id`. Read only."""
    rec = account_check_record(conn, account_id)
    return bool(rec and rec.get("state") == "wrong_account")


def clear_account_check(conn: sqlite3.Connection, account_id: str, *, commit: bool = True) -> None:
    """Delete any stored app-bridge check record for `account_id`."""
    conn.execute("DELETE FROM kv WHERE key=?", (f"{ACCOUNT_CHECK_PREFIX}{account_id}",))
    if commit:
        conn.commit()


def connect_flag(conn: sqlite3.Connection, account_id: str, now: datetime | None = None) -> dict[str, str] | None:
    """The live kv `cr_connect_needed:<account_id>` flag ({"platform", "text", "ts"}) while it is younger than
    CONNECT_FLAG_HOURS, else None (missing, unreadable or old). Read only."""
    raw = kv_get(conn, f"{CONNECT_FLAG_PREFIX}{account_id}")
    if not raw:
        return None
    try:
        d = json.loads(raw)
        seen = datetime.fromisoformat(str(d["ts"]))
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(d, dict):
        return None
    seen = seen if seen.tzinfo else seen.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    if now - seen >= timedelta(hours=CONNECT_FLAG_HOURS):
        return None
    return {"platform": str(d.get("platform") or ""), "text": str(d.get("text") or ""), "ts": str(d["ts"])}


def set_connect_flag(conn: sqlite3.Connection, account_id: str, platform: str, text: str) -> None:
    """Stamp kv `cr_connect_needed:<account_id>` with now (the 12 hour clock restarts)."""
    kv_set(conn, f"{CONNECT_FLAG_PREFIX}{account_id}", json.dumps({"platform": platform, "text": text, "ts": iso()}))


def clear_connect_flag(conn: sqlite3.Connection, account_id: str) -> None:
    """Delete the flag (a submission from the account was accepted)."""
    conn.execute("DELETE FROM kv WHERE key=?", (f"{CONNECT_FLAG_PREFIX}{account_id}",))
    conn.commit()


PAUSED_FLAG_HOURS = 24  # a campaign whose join page showed it paused or out of budget is not live for 24 hours
UNSEEN_NOT_LIVE = 3  # absent from the marketplace listing in 3 completed scout runs of its source means not live


def paused_flag(conn: sqlite3.Connection, campaign_id: str, now: datetime | None = None) -> dict[str, str] | None:
    """The live kv `paused:<campaign_id>` entry ({"text", "ts"}) while younger than PAUSED_FLAG_HOURS, else None."""
    raw = kv_get(conn, f"paused:{campaign_id}")
    if not raw:
        return None
    try:
        d = json.loads(raw)
        seen = datetime.fromisoformat(str(d["ts"]).replace("Z", "+00:00"))
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(d, dict):
        return None
    seen = seen if seen.tzinfo else seen.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    if now - seen >= timedelta(hours=PAUSED_FLAG_HOURS):
        return None
    return {"text": str(d.get("text") or ""), "ts": str(d["ts"])}


def set_paused_flag(conn: sqlite3.Connection, campaign_id: str, text: str, now: datetime | None = None) -> None:
    """Write kv `paused:<campaign_id>` = JSON {"text": "<at most 200 chars>", "ts": "<iso>"}."""
    kv_set(conn, f"paused:{campaign_id}", json.dumps({"text": str(text or "")[:200], "ts": iso(now)}))


def unseen_count(conn: sqlite3.Connection, campaign_id: str) -> int:
    """Number of consecutive completed scout runs of its source in which `campaign_id` was absent."""
    try:
        return int(kv_get(conn, f"unseen:{campaign_id}", "0") or 0)
    except (TypeError, ValueError):
        return 0


def kv_incr(conn: sqlite3.Connection, key: str) -> int:
    n = int(kv_get(conn, key, "0") or 0) + 1
    kv_set(conn, key, n)
    return n


def record_bot_job(
    conn: sqlite3.Connection,
    job_id: str,
    created_at: str | None = None,
    commit: bool = True,
) -> None:
    """Record a publikclip job_id created by this bot so janitor manages only bot-owned folders."""
    jid = str(job_id or "").strip()
    if not jid:
        return
    conn.execute(
        "INSERT OR IGNORE INTO bot_jobs(job_id, created_at) VALUES(?, ?)",
        (jid, created_at or iso()),
    )
    if commit:
        conn.commit()


def bot_job_ids(conn: sqlite3.Connection) -> set[str]:
    """Return all job_ids recorded in bot_jobs (empty set if the table is absent)."""
    try:
        rows = conn.execute("SELECT job_id FROM bot_jobs").fetchall()
    except sqlite3.OperationalError:
        return set()
    return {str(r[0]).strip() for r in rows if r[0] and str(r[0]).strip()}


# ---- typed helpers -------------------------------------------------------------

def save_campaign(conn: sqlite3.Connection, c: Campaign, status: str | None = None) -> None:
    conn.execute(
        """INSERT INTO campaigns(id,source,url,json,score,status,fetched_at) VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET source=excluded.source,url=excluded.url,json=excluded.json,
             score=excluded.score,fetched_at=excluded.fetched_at,
             status=COALESCE(?, campaigns.status)""",
        (c.id, c.source, c.url, c.to_json(), c.score, status or "open", c.fetched_at or iso(), status),
    )
    conn.commit()


def upsert_campaign(conn: sqlite3.Connection, c: Campaign, status: str | None = None) -> None:
    save_campaign(conn, c, status=status if status is not None else getattr(c, "status", None))


def load_campaign(row: sqlite3.Row | None) -> Campaign | None:
    if row is None:
        return None
    c = Campaign.from_json(row["json"])
    c.score = row["score"] or c.score
    if row["status"]:
        c.status = row["status"]
    return c


def set_campaign_status(conn: sqlite3.Connection, campaign_id: str, status: str) -> None:
    """Move a campaign to a new status (also keeps the json copy in step)."""
    conn.execute("UPDATE campaigns SET status=? WHERE id=?", (status, campaign_id))
    row = conn.execute("SELECT json FROM campaigns WHERE id=?", (campaign_id,)).fetchone()
    if row:
        try:
            d = json.loads(row["json"])
            d["status"] = status
            conn.execute("UPDATE campaigns SET json=? WHERE id=?", (json.dumps(d, default=str, sort_keys=True), campaign_id))
        except ValueError:
            pass
    conn.commit()


def get_campaign(conn: sqlite3.Connection, campaign_id: str) -> Campaign | None:
    return load_campaign(conn.execute("SELECT * FROM campaigns WHERE id=?", (campaign_id,)).fetchone())


def save_source(conn: sqlite3.Connection, s: Source) -> None:
    row = conn.execute("SELECT campaign_id, path FROM sources WHERE sha256=?", (s.sha256,)).fetchone()
    if row is None:
        conn.execute("INSERT INTO sources(sha256,campaign_id,path,created_at) VALUES(?,?,?,?)",
                     (s.sha256, s.campaign_id, s.path, iso()))
    elif row["campaign_id"] == s.campaign_id and not (row["path"] and Path(row["path"]).exists()) and s.path:
        conn.execute("UPDATE sources SET path=? WHERE sha256=?", (s.path, s.sha256))
    conn.commit()


def save_clip(conn: sqlite3.Connection, c: ClipRecord, status: str = "ready", *, exclude_reason: str | None = None) -> None:
    """Store a new clip; a clip that exists stays as it is. With `hold-new on` a new ready clip is stored as held, in the
    same transaction, so that no posting pass can see it before somebody has checked and released it."""
    why = (kv_get(conn, HOLD_NEW_KEY) or "") if status == "ready" else ""
    if why:
        status = "excluded"
    body = c.to_json()
    if exclude_reason and status == "excluded":
        body = json.dumps({**json.loads(body), "exclude_reason": exclude_reason}, sort_keys=True)
    added = conn.execute(
        "INSERT OR IGNORE INTO clips(id,campaign_id,source_sha256,path,json,score,status,created_at,job_id,clip_index) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (c.id, c.campaign_id, c.source_sha256, c.path, body, c.score, status, iso(), c.job_id, c.clip_index),
    ).rowcount
    if why and added == 1:
        kv_set(conn, f"{CLIP_HOLD_PREFIX}{c.id}", json.dumps({"reason": why, "ts": iso(), "by": "hold-new"}), commit=False)
    if exclude_reason and status == "excluded" and added == 1:
        kv_set(conn, f"exclude_reason:{c.id}", exclude_reason, commit=False)
    conn.commit()


def get_clip(conn: sqlite3.Connection, clip_id: str) -> ClipRecord | None:
    """The clip row as a ClipRecord. The json column is the record; the table columns fill any key it lacks, so a
    row written with a partial json (or by hand) still loads instead of crashing the loop."""
    row = conn.execute("SELECT * FROM clips WHERE id=?", (clip_id,)).fetchone()
    if row is None:
        return None
    try:
        d = json.loads(row["json"] or "{}")
    except ValueError:
        d = {}
    if not isinstance(d, dict):
        d = {}
    cols = set(row.keys())
    for key, col in (("id", "id"), ("campaign_id", "campaign_id"), ("source_sha256", "source_sha256"),
                     ("path", "path"), ("score", "score"), ("job_id", "job_id"), ("clip_index", "clip_index")):
        if col in cols and d.get(key) in (None, ""):
            d[key] = row[col]
    d.setdefault("duration_s", 0.0)
    return ClipRecord.from_dict(d)


def record_event(conn: sqlite3.Connection, account_id: str, kind: str, detail: str = "",
                 ts: datetime | None = None, commit: bool = True) -> None:
    conn.execute("INSERT INTO account_events(account_id,ts,kind,detail) VALUES(?,?,?,?)",
                 (account_id, iso(ts), kind, detail))
    if commit:
        conn.commit()


HALF_VOLUME_DAYS = 7  # (prior) how long half volume lasts after a stop ends
FULL_VOLUME_RESUME = "full volume:"  # a 'resumed' detail starting with this: the stop was only a sign-in problem


def _event_time(v: Any) -> datetime | None:
    """account_events.ts as an aware UTC datetime (stored as ISO 8601 UTC; a naive value is read as UTC)."""
    if v in (None, ""):
        return None
    try:
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(float(v), tz=timezone.utc)
        dt = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def block_windows(conn: sqlite3.Connection, account_id: str, hours: float = 48.0) -> tuple[datetime | None, datetime | None]:
    """(stop_ends, half_volume_ends) for an account, both aware UTC or None. The ONE reading of account_events.

    Walks the events oldest first. A blocking event (challenge, captcha, login_required, action_block) stops the
    account for `hours` and starts the half volume stretch that follows the stop; a later blocking event re-blocks
    from its own time; a later 'resumed' ends the stop at once and starts half volume from the resume time. A
    'resumed' with no stop before it changes nothing. Neither value says whether it is still in the future: the
    caller compares them with ITS `now` (blocked_until does, pacing.block_state hands them to next_slot).
    A 'resumed' whose detail starts with FULL_VOLUME_RESUME ends the half volume that login_required events caused,
    never the one a challenge, captcha or action_block caused, and it ends no such stop either."""
    return _windows(conn, account_id, hours)[:2]


def hard_half_until(conn: sqlite3.Connection, account_id: str, hours: float = 48.0) -> datetime | None:
    """End of the careful week after the last challenge, captcha or action_block (aware UTC), None without one."""
    return _windows(conn, account_id, hours)[2]


def _windows(conn: sqlite3.Connection, account_id: str, hours: float) -> tuple[datetime | None, datetime | None, datetime | None]:
    hours = float(hours or 48.0)
    rows = conn.execute("SELECT ts, kind, detail FROM account_events WHERE account_id=? ORDER BY ts ASC, rowid ASC",
                        (account_id,)).fetchall()
    stop_end: datetime | None = None
    half_end: datetime | None = None
    hard_stop: datetime | None = None  # the same two values counting only platform actions, not sign-in problems
    hard_half: datetime | None = None
    hard_open = False  # a platform action no resume has answered yet: only the first resume after it moves its week
    for r in rows:
        ts = _event_time(r["ts"])
        if ts is None:
            continue
        if r["kind"] in BLOCKING_EVENTS:
            stop_end = ts + timedelta(hours=hours)
            half_end = stop_end + timedelta(days=HALF_VOLUME_DAYS)
            if r["kind"] != "login_required":
                hard_stop, hard_half, hard_open = stop_end, half_end, True
        elif r["kind"] == "resumed" and stop_end is not None and str(r["detail"] or "").startswith(FULL_VOLUME_RESUME):
            stop_end = max(ts, hard_stop) if hard_stop is not None else min(stop_end, ts)
            half_end = hard_half
            hard_open = False
        elif r["kind"] == "resumed" and stop_end is not None:
            stop_end = min(stop_end, ts)
            half_end = ts + timedelta(days=HALF_VOLUME_DAYS)
            if hard_stop is not None and hard_open:
                hard_stop, hard_half, hard_open = min(hard_stop, ts), half_end, False
    return stop_end, half_end, hard_half


def blocked_until(conn: sqlite3.Connection, account_id: str, hours: float = 48.0,
                  now: datetime | None = None) -> datetime | None:
    """End of the current stop (aware UTC) when `now` is still before it, else None. `now` defaults to the real
    clock; the loop always passes its own so the gate and pacing.block_state agree for any time."""
    end, _half = block_windows(conn, account_id, hours)
    if end is None:
        return None
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.astimezone()  # naive means machine local, like the rest of the loop
    return end if end > now else None


def new_id() -> str:
    return uuid.uuid4().hex[:12]


# SITE-7: a clip handed in to a marketplace stays handed in after the marketplace answers.
HANDED_IN = ("submitted", "approved", "paid", "rejected")
HANDED_IN_SQL = "('submitted', 'approved', 'paid', 'rejected')"


def insert_submission(
    conn: sqlite3.Connection,
    *,
    post_id: int | str | None,
    campaign_id: str,
    status: str = "submitted",
    marketplace_ref: str | None = None,
    submitted_at: str | None = None,
    cr_status: str | None = None,
    cr_submission_id: str | None = None,
    submission_id: str | None = None,
) -> Submission:
    """Persist or return an existing submission row. `post_id` <= 0 or None is stored as NULL for URL-only submissions."""
    pid_db: int | None = None
    if post_id not in (None, "", "0", 0):
        try:
            cand = int(post_id)
            if cand > 0:
                pid_db = cand
        except (TypeError, ValueError):
            pid_db = None

    if pid_db is not None:
        existing = conn.execute(
            "SELECT id, status, marketplace_ref FROM submissions WHERE post_id=?",
            (pid_db,),
        ).fetchone()
        if existing is not None:
            return Submission(
                id=str(existing["id"]),
                post_id=str(pid_db),
                campaign_id=campaign_id,
                status=str(existing["status"] or status),
                marketplace_ref=existing["marketplace_ref"],
            )
    elif marketplace_ref:
        existing = conn.execute(
            "SELECT id, status, marketplace_ref FROM submissions WHERE campaign_id=? AND marketplace_ref=?",
            (campaign_id, marketplace_ref),
        ).fetchone()
        if existing is not None:
            return Submission(
                id=str(existing["id"]),
                post_id="",
                campaign_id=campaign_id,
                status=str(existing["status"] or status),
                marketplace_ref=existing["marketplace_ref"],
            )

    sid = submission_id or new_id()
    ts = submitted_at or iso()
    eff_cr_status = cr_status if cr_status is not None else ("pending" if status == "submitted" else None)
    conn.execute(
        """INSERT INTO submissions(
             id, post_id, campaign_id, status, marketplace_ref, submitted_at,
             cr_status, cr_submission_id
           ) VALUES (?,?,?,?,?,?,?,?)""",
        (sid, pid_db, campaign_id, status, marketplace_ref, ts, eff_cr_status, cr_submission_id),
    )
    conn.commit()
    return Submission(
        id=sid,
        post_id=str(pid_db) if pid_db is not None else "",
        campaign_id=campaign_id,
        status=status,
        marketplace_ref=marketplace_ref,
    )


def update_submission_sync(
    conn: sqlite3.Connection,
    submission_id: str,
    *,
    status: str | None = None,
    cr_status: str | None = None,
    cr_submission_id: str | None = None,
    cr_views: int | None = None,
    views_to_min: int | None = None,
    accrued_gross_usd: float | None = None,
    accrued_net_usd: float | None = None,
    paid_usd: float | None = None,
    payout_status: str | None = None,
    payout_complete_at: str | None = None,
    rejection_note: str | None = None,
    marketplace_ref: str | None = None,
    commit: bool = True,
) -> bool:
    """Update synced marketplace review, view, and payout columns on an existing `submissions` row."""
    updates: list[str] = []
    params: list[Any] = []
    fields = (
        ("status", status),
        ("cr_status", cr_status),
        ("cr_submission_id", cr_submission_id),
        ("cr_views", cr_views),
        ("views_to_min", views_to_min),
        ("accrued_gross_usd", accrued_gross_usd),
        ("accrued_net_usd", accrued_net_usd),
        ("paid_usd", paid_usd),
        ("payout_status", payout_status),
        ("payout_complete_at", payout_complete_at),
        ("rejection_note", rejection_note),
        ("marketplace_ref", marketplace_ref),
    )
    for col, val in fields:
        if val is not None:
            updates.append(f"{col}=?")
            params.append(val)
    if not updates:
        return False
    params.append(submission_id)
    cur = conn.execute(f"UPDATE submissions SET {', '.join(updates)} WHERE id=?", params)
    if commit:
        conn.commit()
    return bool(cur.rowcount)
