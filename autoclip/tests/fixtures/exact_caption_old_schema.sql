CREATE TABLE account_events(
  account_id TEXT, ts TEXT, kind TEXT, detail TEXT);
CREATE TABLE campaigns(
  id TEXT PRIMARY KEY, source TEXT, url TEXT, json TEXT, score REAL DEFAULT 0,
  status TEXT DEFAULT 'open', fetched_at TEXT);
CREATE TABLE clips(
  id TEXT PRIMARY KEY, campaign_id TEXT, source_sha256 TEXT, path TEXT, json TEXT,
  score REAL DEFAULT 0, status TEXT DEFAULT 'ready', created_at TEXT);
CREATE TABLE fix_attempts(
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
CREATE TABLE fix_bundles(
  id TEXT PRIMARY KEY,
  sig TEXT NOT NULL, stage TEXT NOT NULL,
  path TEXT NOT NULL,
  created_at TEXT NOT NULL, attempt INTEGER NOT NULL, git_sha TEXT);
CREATE TABLE fix_promotions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sig TEXT NOT NULL, attempt_id INTEGER NOT NULL,
  repo TEXT NOT NULL, base_branch TEXT NOT NULL,
  merged_sha TEXT NOT NULL, pushed INTEGER NOT NULL DEFAULT 0,
  promoted_at TEXT NOT NULL,
  picked_up_at TEXT, picked_up_sha TEXT, verified_at TEXT);
CREATE TABLE fix_signatures(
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
CREATE TABLE kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE learn_arms(
  dimension TEXT NOT NULL, arm TEXT NOT NULL,
  n INTEGER NOT NULL,
  reward_mean REAL, value_mean_usd REAL,
  alpha REAL, beta REAL, p_best REAL, share REAL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(dimension, arm));
CREATE TABLE learn_changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  dimension TEXT NOT NULL,
  subject TEXT,
  old_value TEXT, new_value TEXT,
  n_obs INTEGER,
  line TEXT NOT NULL);
CREATE TABLE learn_obs(
  post_id INTEGER PRIMARY KEY,
  posted_at TEXT NOT NULL,
  account_id TEXT, platform TEXT, campaign_id TEXT,
  campaign_group TEXT, length_bucket TEXT, hook_archetype TEXT, caption_preset TEXT, hour_block TEXT,
  value_usd REAL NOT NULL,
  reward REAL NOT NULL,
  blocked_after INTEGER NOT NULL DEFAULT 0,
  final INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL);
CREATE TABLE learn_policy(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE TABLE marketplace_connections(
  marketplace TEXT PRIMARY KEY,
  profile_dir TEXT NOT NULL,
  status TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  last_checked_at TEXT, last_connected_at TEXT, created_at TEXT NOT NULL);
CREATE TABLE metrics(
  post_id INTEGER, ts TEXT, views INTEGER, likes INTEGER, comments INTEGER, source TEXT);
CREATE TABLE posts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, clip_id TEXT, account_id TEXT, platform TEXT,
  idempotency_key TEXT UNIQUE, status TEXT, post_url TEXT, post_id TEXT,
  verified_public INTEGER DEFAULT 0, short_confirmed INTEGER DEFAULT 0,
  evidence_dir TEXT, error TEXT, posted_at TEXT);
CREATE TABLE research_cache(
  key TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  ttl_s INTEGER NOT NULL,
  payload_json TEXT NOT NULL);
CREATE TABLE research_runs(
  id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
  status TEXT NOT NULL,
  stats_json TEXT NOT NULL DEFAULT '{}');
CREATE TABLE research_snapshots(
  url TEXT NOT NULL, observed_at TEXT NOT NULL, views INTEGER NOT NULL,
  PRIMARY KEY(url, observed_at));
CREATE TABLE research_suggestions(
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
CREATE TABLE source_origin(
  sha256 TEXT PRIMARY KEY, campaign_id TEXT NOT NULL, video_url TEXT NOT NULL,
  suggestion_id TEXT, created_at TEXT NOT NULL);
CREATE TABLE sources(
  sha256 TEXT PRIMARY KEY, campaign_id TEXT, path TEXT, created_at TEXT);
CREATE TABLE submissions(
  id TEXT PRIMARY KEY, post_id INTEGER UNIQUE, campaign_id TEXT, status TEXT,
  marketplace_ref TEXT, submitted_at TEXT, paid_usd REAL DEFAULT 0,
  cr_status TEXT, cr_submission_id TEXT, cr_views INTEGER, views_to_min INTEGER,
  accrued_gross_usd REAL DEFAULT 0, accrued_net_usd REAL DEFAULT 0,
  payout_status TEXT, payout_complete_at TEXT, rejection_note TEXT);
CREATE INDEX idx_events_account ON account_events(account_id, ts);
CREATE INDEX idx_fix_sig_lane ON fix_signatures(lane, status);
CREATE INDEX idx_learn_changes_ts ON learn_changes(ts);
CREATE INDEX idx_metrics_post ON metrics(post_id, ts);
CREATE INDEX idx_posts_account ON posts(account_id, posted_at);
CREATE INDEX idx_rs_campaign ON research_suggestions(campaign_id, kind, status, score);
