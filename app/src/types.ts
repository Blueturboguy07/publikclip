export interface PipelineEvent {
  event: string
  stage?: string
  fraction?: number
  message?: string
  job_id?: string
  ok?: boolean
  error?: string
  status?: string
  step?: string
  reason?: string
  top_up_url?: string | null
  has_brief?: boolean
  ref_count?: number
  summary?: string
  http_status?: number
  [key: string]: unknown
}

export interface StageProgress {
  fraction: number
  message: string
  status?: string
  step?: string
  reason?: string
  top_up_url?: string | null
  has_brief?: boolean
  ref_count?: number
  summary?: string
  http_status?: number
}

export interface ResearchBriefRef {
  id: string
  platform: string
  url: string
  author?: string | null
  caption?: string
  views?: number | null
  likes?: number | null
  duration_seconds?: number | null
  published_at?: string | null
}

export interface ResearchBrief {
  schema: 'research/1'
  summary: string
  hooks: { text: string; why: string; refs: string[] }[]
  formats: { name: string; how: string; refs: string[] }[]
  length_seconds: { min: number; max: number; refs: string[] } | null
  editing: { rule: string; refs: string[] }[]
  look_for: { moment: string; refs: string[] }[]
  avoid: { what: string; refs: string[] }[]
  references: ResearchBriefRef[]
}

export interface ClipResearchBasis {
  summary?: string
  length_in_range?: boolean | null
  matched_hooks?: string[]
  matched_moments?: string[]
  matched_formats?: string[]
  matched_editing?: string[]
  avoid_flags?: string[]
  reasons?: string[]
  score_delta?: number
  references: ResearchBriefRef[]
}

export interface ResearchStageResult {
  id?: string | null
  object?: 'research'
  status: 'running' | 'done' | 'skipped' | 'failed' | 'not_enough_evidence' | string
  step?: string
  reason?: string | null
  http_status?: number | null
  top_up_url?: string | null
  llm_mode?: string
  topic?: string
  brief: ResearchBrief | null
  charge_micros?: number
  reused?: boolean
}

export interface Adjustment {
  rule: string
  factor: number
  reason: string
}

export interface MusicBrief {
  genre: string
  instruments: string[]
  mood: string
  theme: string
  energy: string
  bpm_range: string
  duck_intensity: string
  mood_prior?: string
  alternatives: { genre: string; mood: string; bpm_range: string }[]
}

export interface Clip {
  start: number
  end: number
  score: number
  best_platform: string
  platform_scores: Record<string, number>
  subscores: Record<string, number>
  adjustments: Adjustment[]
  signals_fired: string[]
  signals_missing: string[]
  confidence: string
  summary: string
  arousal_pct: number
  heatmap_pct: number | null
  curve_score: number
  music: MusicBrief | null
  t1_raw?: Record<string, unknown>
  research_basis?: ClipResearchBasis | null
}

export interface RenderOutput {
  clip: number
  path: string
  score: number
  best_platform: string
  duration: number
  words: number
  event_tags: number
  research_basis?: ClipResearchBasis | null
}

export interface JobResults {
  job_id: string
  dir: string
  ingest: {
    title: string
    heatmap: unknown[] | null
    probe: { duration_sec: number; width: number; height: number }
  } | null
  research?: ResearchStageResult | null
  score: {
    clips: Clip[]
    llm_mode: string
    model: string
    scored_count: number
    /** publik API only (0.2.12+): the gateway's charges for this run's scoring calls */
    cost_micros?: number | null
    calls?: number | null
  } | null
  render: { outputs: RenderOutput[]; emoji_ok: boolean; caption_preset: string } | null
  events: { counts: Record<string, number>; timeline: unknown[]; arousal_source: string } | null
  candidates: { count: number; effective_weights: Record<string, number>; heatmap_present: boolean } | null
}

export interface JobSummary {
  id: string
  title: string | null
  ingested: boolean
  rendered: boolean
  /** the video file or URL as given (job.json, 0.2.12+; older jobs: the ingested file) */
  source?: string | null
  /** the last status the pipeline wrote: pending | running | done | failed */
  status?: string | null
  /** "<stage>: <message>" when the job failed */
  error?: string | null
  /** local time the job was made, "2026-12-11T15:15:02" */
  started_at?: string | null
}

export interface SetupState {
  has_gemini_key: boolean
  onboarded: boolean
}

/** publik_status: everything the UI shows about publik API — never the key. */
export interface UpdateNotice {
  current: string
  latest: string | null
  update_available: boolean
  url: string
}

export interface PublikStatus {
  /** the publik module saw claim_state "claimed" for this computer's install */
  signed_in: boolean
  handle: string | null
  /** how the app pays for AI: "publik" (stored by the gate at sign-in, or Connect your plan) / "own_key" (Use my own key) */
  choice: 'publik' | 'own_key' | null
  /** what resolve_provider() picks for a run: the install key, the own Gemini key, or neither yet */
  provider: 'publik' | 'own' | 'needs_own_key'
  balance_micros: number | null
  plan: { kind: 'none' | 'plan' | 'pack'; label: string | null }
  /** the one link for money: the wallet's top_up_url */
  top_up_url: string
  wallet_url: string
  /** the plans page; a plan starts with the 7-day free trial (a card is needed) */
  plans_url?: string
  has_gemini_key: boolean
  /** ~/.publikclip/publik-status.json, written by the pipeline after every publik API call */
  last_call: {
    needs_credit?: boolean
    message?: string | null
    top_up_url?: string | null
    disconnected?: boolean
  }
  /** publik_refresh only: true when GET /wallet answered */
  refreshed?: boolean | null
}

/* ---------- music / sfx library ---------- */

export interface LibraryItem {
  id: string
  path: string
  kind: 'music' | 'sfx'
  name: string
  duration: number
  bpm: number | null
  tags: string[]
  source: 'local' | 'freesound' | 'jamendo'
  source_id: string | null
  source_url: string | null
  licence: string | null
  attribution: string | null
  added_at: string
}

export interface AudioItem {
  id: string
  library_id: string
  path: string
  kind: 'music' | 'sfx'
  start: number
  duration: number
  gain_db: number
  fade_in: number
  fade_out: number
  loop: boolean
  duck: boolean
  suggested: boolean
}

export interface OnlineAudioResult {
  source: 'freesound' | 'jamendo'
  source_id: string
  name: string
  duration: number
  tags: string[]
  kind: 'music' | 'sfx'
  licence: string
  attribution: string
  download_url: string
  page_url: string
  rating: number
  downloads: number
}

export interface AudioKeysStatus {
  has_freesound_key: boolean
  has_jamendo_key: boolean
}

/* ---------- the Instagram loop ---------- */

export interface LoopMetrics {
  views?: number | null
  reach?: number | null
  likes?: number | null
  comments?: number | null
  saved?: number | null
  shares?: number | null
  reposts?: number | null
  total_interactions?: number | null
  ig_reels_avg_watch_time?: number | null
  ig_reels_video_view_total_time?: number | null
  reels_skip_rate?: number | null
}

export interface LoopLinked {
  job_id: string
  clip_index: number
  media_id: string | null
  link_source: string
  linked_at: number
  score: number
  reels_score: number
  config_version: number
  subscores: Record<string, number> | null
  adjustments: Adjustment[] | null
  signals_fired: string[] | null
  signals_missing: string[] | null
  summary: string
  clip_duration: number | null
  clip_thumb: string | null
  ig_thumb: string | null
  permalink: string | null
  caption: string | null
  posted_at: number | null
  media_deleted: boolean
  media_age_hours: number | null
  settling: boolean
  metrics: LoopMetrics | null
  snapshots: { age_hours: number | null; views: number | null }[]
  snapshot_count: number
}

export interface LoopSuggestion {
  media_id: string
  job_id: string
  clip_index: number
  confidence: number
  clip_summary: string
  clip_duration: number | null
  clip_thumb: string | null
  clip_reels_score: number | null
}

export interface LoopUnlinked {
  media_id: string
  thumb: string | null
  permalink: string | null
  caption: string
  posted_at: number | null
  duration_s: number | null
  copyright_flagged: boolean
  suggestion: LoopSuggestion | null
}

export interface LoopClip {
  job_id: string
  clip_index: number
  summary: string
  duration: number | null
  reels_score: number | null
  thumb: string | null
  linked: boolean
}

export interface CalibrationVersion {
  version: number
  constants: Record<string, number>
  fitted_from_n?: number | null
  spearman_rho?: number | null
  pairwise_acc?: number | null
  note?: string | null
  created_at?: number | null
}

export interface LoopReport {
  pairs: number
  ready: boolean
  note?: string
  spearman_rho?: number | null
  pairwise_accuracy?: number | null
  kendall_tau?: number | null
}

export interface LoopOverview {
  connected: boolean
  username: string | null
  last_synced_at: number | null
  linked: LoopLinked[]
  unlinked: LoopUnlinked[]
  clip_library: LoopClip[]
  report: LoopReport
  calibration: {
    active: CalibrationVersion
    history: CalibrationVersion[]
    qualifying_outcomes: number
    recomputable_outcomes: number
    threshold: number
  }
}

export interface SyncSummary {
  ok: boolean
  error?: string
  username?: string
  new_media?: number
  thumbs_cached?: number
  snapshots_pulled?: number
  tombstoned?: number
  fit?: { applied: boolean; version?: number; reason?: string }
}

/* ---------- research (autoclip), mirrors RESEARCH.md 8.3 and 9.2 ---------- */

export interface ResearchMoment {
  start_s: number
  end_s: number
  weight?: number
  origin?: string
  note?: string
}

export type ResearchStatus = 'new' | 'queued' | 'used' | 'dismissed' | 'expired'

export interface ResearchSuggestion {
  id: string
  campaign_id: string
  campaign_title: string
  marketplace: string
  kind: 'source' | 'reference'
  url: string
  title: string
  channel: string
  thumbnail: string
  score: number
  reason: string
  moments: ResearchMoment[]
  /** the numbers behind the score (RESEARCH.md 5.1); reference rows carry followers, views, perf */
  metrics: {
    views?: number
    followers?: number
    perf?: number
    vph?: number
    requires_join?: boolean
    [key: string]: unknown
  }
  related_source_url: string | null
  status: ResearchStatus
  stale: boolean
  created_at: string
  updated_at: string
}

export interface ResearchRunInfo {
  id: string
  status: 'ok' | 'partial' | 'rate_limited' | 'error' | 'busy' | 'disabled'
  finished_at: string | null
  stats?: Record<string, unknown>
}

export interface ResearchList {
  ok: boolean
  schema?: number
  generated_at?: string
  last_run: ResearchRunInfo | null
  cooldowns: { host: string; until: string }[]
  suggestions: ResearchSuggestion[]
  /** set when ok is false */
  error?: string
  message?: string
}

export interface ResearchAvailability {
  available: boolean
  reason?: string
  home: string
}

export type ConnectionState = 'not_connected' | 'needs_login' | 'connected' | 'unverified' | 'busy'

export interface MarketplaceConnection {
  marketplace: string
  status: ConnectionState
  detail?: string
  last_checked_at?: string | null
  last_connected_at?: string | null
}

export interface ConnectionsResult {
  ok: boolean
  connections: MarketplaceConnection[]
  error?: string
  message?: string
}

/** What `research queue` prints (RESEARCH.md 8.3). */
export interface ResearchQueueResult {
  ok: boolean
  id?: string
  already_queued?: boolean
  mode?: 'loop' | 'app'
  campaign_id?: string
  source_url?: string
  hints_file?: string
  error?: string
  message?: string
}

export interface ResearchActionResult {
  ok: boolean
  error?: string
  message?: string
}


/* ---------- marketplace campaigns & unified earnings (ContentRewards, Clipster, Vyro) ---------- */

export interface MarketplaceCampaign {
  id: string
  source: 'contentrewards' | 'clipster' | 'vyro' | string
  title: string
  url: string
  status: string
  kind: string
  score: number
  gated: boolean
  gate_reasons: string[]
  is_beast_games: boolean
  recommended_preset: string
  platforms: string[]
  cpm_by_platform: Record<string, number>
  us_rates_by_platform: Record<string, number>
  us_zero_platforms: string[]
  us_payable_platforms: string[]
  min_views: number
  max_payout_per_clip: number | null
  budget_total: number | null
  budget_spent: number | null
  budget_remaining: number | null
  ends_at: string | null
  payout_delay_days: number | null
  requires_application: boolean
  required_tags: string[]
  required_mentions: string[]
  min_length_s: number | null
  max_length_s: number | null
  source_footage_urls: string[]
  ready_clips_count: number
  submissions_count: number
  brief_summary: string
}

export interface MarketplaceCampaignsResult {
  ok: boolean
  scouted?: number
  connections?: Record<string, MarketplaceConnection>
  counts: {
    total: number
    contentrewards: number
    clipster: number
    vyro: number
    beast_games: number
  }
  campaigns: MarketplaceCampaign[]
  error?: string
  message?: string
}

export interface MarketplaceClipResult {
  ok: boolean
  campaign_id: string
  title: string
  marketplace: string
  source_url: string
  recommended_preset: string
  required_tags: string[]
  required_mentions: string[]
  error?: string
  message?: string
}

export interface MarketplaceSubmitResult {
  ok: boolean
  status: string
  submission_id: string
  campaign_id: string
  campaign_title?: string
  marketplace: string
  post_url: string
  marketplace_ref: string
  message?: string
  error?: string
}

export interface MarketplaceBucket {
  marketplace: string
  total: number
  approved: number
  paid: number
  pending: number
  rejected: number
  accrued_gross_usd: number
  accrued_net_usd: number
  paid_usd: number
  wallet_balance_usd: number
  last_synced_at: string | null
}

export interface MarketplaceSubmissionRow {
  id: string
  campaign_id: string
  campaign_title: string
  marketplace: string
  platform: string
  post_url: string
  cr_status: string
  marketplace_views: number
  views_to_min: number
  accrued_gross_usd: number
  accrued_net_usd: number
  paid_usd: number
  rejection_note: string
  submitted_at: string
  last_synced_at: string
}

export interface MarketplaceEarningsResult {
  ok: boolean
  total: number
  approved: number
  paid: number
  pending: number
  rejected: number
  accrued_gross_usd: number
  accrued_net_usd: number
  paid_usd: number
  by_marketplace: Record<string, MarketplaceBucket>
  submissions: MarketplaceSubmissionRow[]
  error?: string
  message?: string
}

export interface MarketplaceSyncResult {
  ok: boolean
  sync_results: Record<string, unknown>
  earnings: MarketplaceEarningsResult
  error?: string
  message?: string
}

/* ---------- the bot bridge: `autoclip app <verb>` (src-tauri/src/bot.rs) ---------- */

/** Every bridge answer is one of these two. `error` is a plain sentence a screen can show. */
export type BotAnswer<T = object> = ({ ok: true } & T) | { ok: false; code: string; error: string }

export type BotPlatform = 'youtube' | 'instagram' | 'tiktok'
export type AiEngine = 'publik' | 'claude' | 'gemini' | 'ollama'
export type ClipAction = 'approve' | 'hold' | 'drop' | 'retry' | 'post_next'
export type CampaignAction = 'work' | 'skip'
export type AccountState = 'connected' | 'sign_in_again' | 'paused' | 'blocked' | 'not_connected' | 'wrong_account'

/** One account on this computer. Unknown is null, never 0. */
export interface BotAccount {
  id: string
  platform: BotPlatform
  handle: string
  /** the bot's own word; AccountState lists the ones the screens know */
  state: AccountState | (string & {})
  state_why: string | null
  active: boolean | null
  posting: boolean | null
  posts_today: number | null
  daily_cap: number | null
  views: number | null
  next_slot_at: string | null
  last_checked_at: string | null
}

export interface BotState {
  installed: boolean
  running: boolean | null
  pid: number | null
  posting_on: boolean | null
}

export interface BotStatus {
  bot: BotState
  llm: AiEngine | null
  accounts: BotAccount[]
  /** the same shape as the published status.json */
  desk: import('./desk/types').RawStatus | null
}

export interface EngineSetting {
  engine: AiEngine
  claude_installed: boolean
  has_gemini_key: boolean
  /** what the bot said when it was told; null on a plain read */
  bot: BotAnswer | null
}

export interface BotBrowserStatus {
  ready: boolean
  kind: 'chrome' | 'msedge' | 'chromium' | 'custom' | null
  label: string | null
  executable: string | null
  needs_download: boolean
  headless_checks: boolean
  visible_window_reason: string
  visible_window_note: string
}

export interface BotSigninChannel {
  channel_id: string
  handle: string
  title: string
}

export interface BotSigninStart {
  session_id: string
  platform: BotPlatform
  status: string
  browser_ready: boolean
  browser_kind: string | null
  visible_window: boolean
  visible_window_reason: string
  detail: string | null
}

export interface BotSigninStatus {
  session_id: string
  platform: BotPlatform
  status: string
  progress_pct: number | null
  detail: string | null
  browser_kind: string | null
  browser_label: string | null
  visible_window: boolean
  visible_window_reason: string
  channels: BotSigninChannel[]
  account: BotAccount | null
  handle_seen: string | null
  expected_handle: string | null
  reconnected: boolean
  error: string | null
  code: string | null
}

export interface BotSigninPick {
  account: BotAccount
  reconnected: boolean
}
