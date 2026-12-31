export interface PipelineEvent {
  event: string
  /** from a run or a resume, not from a clip edit or a download beside it */
  run?: boolean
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
  headline_missing?: boolean
  research_basis?: ClipResearchBasis | null
}

export interface JobResults {
  job_id: string
  dir: string
  ingest: {
    title: string
    media_path?: string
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
  render: { outputs: RenderOutput[]; emoji_ok: boolean; caption_preset: string
    /** 0.2.15+: the camera these clips were made with */
    camera_settings?: { speaker_change: string } } | null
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

/** publik_status: everything the UI shows about publik API - never the key. */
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

export type ConnectionState = 'not_connected' | 'needs_login' | 'connected' | 'unverified' | 'self_reported' | 'busy'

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


/* ---------- marketplace campaigns & unified earnings (Clipster, Vyro, ContentRewards) ---------- */

export interface MarketplaceCampaign {
  id: string
  source: 'clipster' | 'vyro' | 'contentrewards' | string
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
    clipster: number
    vyro: number
    contentrewards: number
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
  code?: string
  outcome?: string
  reason?: string | null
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

export interface PayoutRow {
  marketplace: string
  label: string
  payout_url: string
  history_url?: string | null
  settings_url?: string | null
  allowed_hosts?: string[]
  checked_on?: string | null
  url_confirmed?: boolean
  min_confirmed?: boolean
  button_confirmed?: boolean
  button_label?: string | null
  cadence_note?: string | null
  fee_note?: string | null
  setup_note?: string | null
  timing_note?: string | null
  sync_supported?: boolean
  sync_reason?: string | null
  bot_browser_allowed?: boolean
  has_signin: boolean
  connection_status?: string
  new_clips_enabled?: boolean
  read: boolean
  last_synced_at: string | null
  ready_to_claim_usd: number | null
  shortfall_usd?: number | null
  waiting_usd: number | null
  waiting_reason: 'review' | 'minimum' | 'campaign_end' | string | null
  waiting_until: string | null
  paid_out_usd: number | null
  min_payout_usd: number | null
  requirement: string | null
  can_claim: boolean
  visible: boolean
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
  payouts?: PayoutRow[]
  claimable_usd?: number | null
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
export type ClipAction = 'approve' | 'hold' | 'drop' | 'retry' | 'post_next' | 'undo_drop'
export type CampaignAction = 'work' | 'skip'
export type AppealMode = 'auto' | 'ask' | 'off'
export type ProfitProfile = 'max' | 'steady' | 'bold' | 'wins'
export type ProfitState = 'keep' | 'test' | 'wait' | 'drop'
export type ClipAdLabel = 'none' | 'hashtag' | 'platform switch' | 'missing'
export type AccountState = 'connected' | 'sign_in_again' | 'paused' | 'blocked' | 'not_connected' | 'wrong_account'

export interface AccountWarmup {
  warmup_day: number | null
  warmup_days: number | null
}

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
  /** hydrated by bot.status() from account_warmup; null when complete or unknown */
  warmup_day?: number | null
  warmup_days?: number | null
  /** present when the same platform+handle is active on another configured computer (AC9) */
  remote_conflict?: BotRemoteConflict | null
}

export interface BotRemoteConflict {
  computer: string
  stale: boolean
  age_minutes: number | null
  status_time: string | null
  reason: string
}

export interface BotAccountRefreshHandleAnswer {
  outcome: 'updated' | 'unchanged' | 'different_account' | 'sign_in_again' | 'blocked'
  changed: boolean
  account_id: string
  old_handle?: string | null
  handle: string
  handle_seen: string | null
  offer_switch: boolean
  detail: string
  account?: BotAccount | null
}

export interface BotOtherComputerSource {
  kind: 'git' | 'folder'
  name: string
  url?: string | null
  branch?: string | null
  path?: string | null
}

export interface BotOtherComputerAccount {
  id: string
  platform: BotPlatform | string
  handle: string | null
  display_name: string
  computer: string
  state: AccountState | string
  state_why: string | null
  active_on_remote: boolean
  posts_today: number | null
  last_post_at: string | null
  views: number | null
  posts_count: number
  url: string | null
  read_only: true
}

export interface BotOtherComputerStatusAnswer {
  configured: boolean
  source: BotOtherComputerSource | null
  computer: string | null
  status_time: string | null
  fetched_at: string | null
  age_minutes: number | null
  stale: boolean
  offline: boolean
  refreshed: boolean
  refresh_error: string | null
  accounts: BotOtherComputerAccount[]
  posts: Array<Record<string, unknown>>
}

export interface BotOtherComputerMoveHereAnswer {
  account_id: string
  platform: string
  handle: string | null
  moved_at: string
}

export interface BotState {
  installed: boolean
  running: boolean | null
  pid: number | null
  posting_on: boolean | null
  paused_by_hand?: boolean
}

export interface BotStatus {
  bot: BotState
  paused_by_hand?: boolean
  llm: AiEngine | null
  accounts: BotAccount[]
  account_warmup?: Record<string, AccountWarmup>
  /** the same shape as the published status.json */
  desk: import('./desk/types').RawStatus | null
  appeals_settings?: { mode: AppealMode; about: string }
}

export interface ProfitRankingItem {
  key: string
  id: string
  title: string
  source: string | null
  joined: boolean
  rank: number | null
  usd_per_clip: number | null
  state: ProfitState | null
  measured: number | null
  needed: number
  reason: string
  blocked?: string | null
}

export interface ProfitGetAnswer {
  enabled: boolean
  profile: ProfitProfile
  profiles: ProfitProfile[]
  ranking: ProfitRankingItem[]
}

export interface ProfitSetAnswer {
  enabled: boolean
  profile: ProfitProfile
  profiles: ProfitProfile[]
}

export interface CampaignJoinedAnswer {
  id: string
  key: string
  source: string
  status: string
  already_joined: boolean
}

export interface SourceCheckDetail {
  ok: boolean
  platform: string
  kind: string
  canonical_url: string
  code: string
  reason: string
  details?: Record<string, unknown>
}

export interface SourceCheckAnswer {
  check?: SourceCheckDetail
  url?: string
  platform?: string
  kind?: string
  message?: string
}

export interface SourceAddAnswer {
  campaign_id: string
  url: string
  sources: string[]
  check?: SourceCheckDetail
  message?: string
}

export interface SourceRemoveAnswer {
  campaign_id: string
  url: string
  sources: string[]
}

export interface CampaignBriefItem {
  row: number
  text: string
  summary: string
  platform?: string
  approvable?: boolean
}

export interface CampaignBriefAnswer {
  campaign_id: string
  revision: string
  blocker: string | null
  will_do: CampaignBriefItem[]
  will_check: CampaignBriefItem[]
  stops: CampaignBriefItem[]
  payout_risks: CampaignBriefItem[]
}

export interface CaptionAnswer {
  clip_id: string
  platform: string
  exact: boolean
  title: string
  caption: string
  title_limit: number
  caption_limit: number
  caption_limits: Record<BotPlatform, number>
  ad_label: string | null
  problems: string[]
}

export type PostOutcome = 'posted' | 'not_posted' | 'unknown'

export interface PostNowAnswer {
  outcome?: PostOutcome
  reason?: string | null
  clip_id: string
  account_id: string
  action: string
  dry_run: boolean
  post_id: number | string | null
  url: string | null
  result: Record<string, unknown>
}

export interface BotPauseAnswer {
  paused_by_hand: boolean
  reason: string
}

export interface BotResumeAnswer {
  paused_by_hand: boolean
  was_paused: boolean
}

export interface AccountResumeAnswer {
  id: string
  resumed: boolean
  full_volume: boolean
  message: string
}

export interface BotLimitsRanges {
  posting_hours: { format: string; min_hour: number; max_hour: number }
  paid_per_day: { min: number; max: number; step: number }
  min_gap_minutes: { min: number; max: number; step: number }
  disk_cap_gb: { min: number; max: number; step: number }
  hold_new_clips: { type: 'boolean' }
}

export interface BotLimitsAnswer {
  posting_hours: string
  paid_per_day: number
  min_gap_minutes: number
  disk_cap_gb: number
  hold_new_clips: boolean
  ranges: BotLimitsRanges
}

export interface BotLimitsChange {
  posting_hours?: string
  paid_per_day?: number
  min_gap_minutes?: number
  disk_cap_gb?: number
  hold_new_clips?: boolean
}

export type MarketplaceName = 'clipster' | 'vyro' | 'clipping' | 'tryshoot' | 'contentrewards'

export type MarketplaceLinkState = 'linked' | 'reconnect' | 'not_linked' | 'unknown'

export interface MarketplaceLinkedAccount {
  id: string
  platform: BotPlatform
  handle: string
  state: MarketplaceLinkState
}

export type ApprovalMode = 'ask_first' | 'automatic'

export interface ReviewClip {
  id: string
  state: 'waiting' | 'approved' | 'posting' | 'posted' | 'skipped' | 'expired' | 'unknown'
  revision: string
  note: string
  wait_until: string | null
  video: string | null
  caption: string
  title: string
  account: string
  platform: string
  campaign: string
  marketplace: string
  cpm: number | null
  min_views: number
  max_payout: number | null
  expires_at: string
  manual: boolean
  hand_in_required?: boolean
  handed_in?: boolean
  hand_in_window_minutes?: number | null
  hand_in_deadline_at?: string | null
  hand_in_seconds_left?: number | null
  hand_in_expired?: boolean
  campaign_url: string | null
  post_url: string | null
  posted_at: string | null
}

export interface ReviewList {
  clips: ReviewClip[]
  count: number
}

export interface BotMarketplaceSetting {
  name: MarketplaceName | string
  new_clips: boolean
  mode?: ApprovalMode
  manual_reason?: string
  terms_note?: string
  sync_supported?: boolean
  sync_reason?: string | null
  bot_browser_allowed?: boolean
  link_supported?: boolean
  accounts_checked_at?: string | null
  accounts?: MarketplaceLinkedAccount[]
}

export interface BotMarketplacesAnswer {
  marketplaces: BotMarketplaceSetting[]
}

export interface BotMarketplaceChange {
  name: MarketplaceName | string
  new_clips: boolean
}

export interface AdLabelCounts {
  with_label: number
  without_label: number
  unknown: number
}

export interface AdLabelStatusAnswer extends AdLabelCounts {
  total: number
  by_platform: Record<string, AdLabelCounts>
  running: boolean
  pid: number | null
  limit_max: number
}

export interface AdLabelFixAnswer {
  started: boolean
  already_running?: boolean
  running?: boolean
  pid?: number | null
  limit: number
  dry_run?: boolean
  rows?: Record<string, unknown>[]
}

export interface AppealDraftSetAnswer {
  appeal: Record<string, unknown> | null
  max_chars: number
  draft_revision?: number
}

export interface ClipQueueAnswer {
  clip_id: string
  account: string
  platform: BotPlatform | (string & {})
  campaign_id: string | null
  campaign_key: string | null
  title: string
  path: string
  state: string
  unpaid: boolean
}

export interface CleanAnswer {
  dry_run: boolean
  file_count: number
  freed_bytes: number
  errors: string[]
}

export interface WipeStayedItem {
  path: string
  reason: string
}

export interface WipeAnswer {
  bot_stopped: boolean
  removed: string[]
  removed_count: number
  stayed: WipeStayedItem[]
  stayed_count: number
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

export type BusinessSourceKind = 'website' | 'instagram' | 'tiktok' | 'youtube'
export type BusinessSocialKind = 'instagram' | 'tiktok' | 'youtube'

export interface DiscoveredProfile {
  id: string
  kind: BusinessSocialKind
  handle: string
  url: string
}

export interface BusinessPost {
  id?: string | null
  url?: string | null
  caption: string
  views: number | null
  published_at?: string | null
}

export interface BusinessSource {
  id: string
  kind: BusinessSourceKind
  input: string
  url: string
  handle?: string | null
  channel_id?: string | null
  name: string
  summary: string
  headings?: string[]
  excerpt?: string
  discovered?: DiscoveredProfile[]
  posts?: BusinessPost[]
  posts_count: number | null
  best_post: {
    caption: string
    views: number | null
    url?: string | null
    published_at?: string | null
  } | null
  fetched_at: number
  charge_micros?: number | null
}

export interface BusinessContextResponse {
  ok: boolean
  sources?: BusinessSource[]
  source?: BusinessSource
  reused?: boolean
  removed?: boolean
  charge_micros?: number
  code?: string
  http_status?: number
  error?: string
  top_up_url?: string | null
}

export interface BotTopicsInfo {
  preferred: string[]
  lanes: string[]
  by_account: Record<string, string>
}

export interface BotTopicsAnswer {
  topics: BotTopicsInfo
}

export interface BotSetupStateAccount extends BotAccount {
  niche?: string
  lane?: string
}

export interface BotSetupStateAnswer {
  home: string
  stage: string
  ready: boolean
  llm: AiEngine | null
  browser_ready: boolean
  bot: { running: boolean; pid: number | null }
  accounts: BotSetupStateAccount[]
  limits: BotLimitsChange
  marketplaces: BotMarketplaceSetting[]
  appeals: { mode: AppealMode; about: string; pending_count?: number }
  profit: { profile: ProfitProfile | null; enabled: boolean | null }
  topics: BotTopicsInfo
  next: {
    stage?: string
    ready: boolean
    human_required: boolean
    why_human?: string | null
    summary: string
    done: unknown[]
  }
  tools: {
    name: string
    verb: string
    flags: string[]
    mutates: boolean
    confirm_required: boolean
    description: string
  }[]
}
