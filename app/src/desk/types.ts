import type { PayoutRow } from '../types'
// The bot's status, as it arrives. Every field is optional on purpose: an older
// bot leaves newer fields out, and a field that is not there reads as unknown.
// The fields marked "app data" come from ops branch app-data (AD1 to AD25 there): absent from an older bot,
// null when the bot could not read them.

export interface RawPost {
  submission_ref?: string | null
  id?: number
  account?: string
  platform?: string
  campaign?: string | null
  status?: string
  url?: string
  post_url?: string
  posted_at?: string
  submission?: string | null
  views?: number | null
  views_at?: string | null
  duration_s?: number | null
  prev_views?: number | null
  views_delta?: number | null
  likes?: number | null
  comments?: number | null
  engagement_pct?: number | null
  engagement_likes_only?: boolean | null
  min_engagement_pct?: number | null
  min_engagement_source?: string | null
  engagement_status?: EngagementStatus | null
  offline?: boolean | null
  read_error?: string | null
  read_at?: string | null
  earned_usd?: number | null
  handle?: string | null
  est_usd?: number | null
  paid_usd?: number | null
  need?: number | null
  min_views?: number | null
  error?: string
  /** app data */
  warmup?: boolean | null
  rejection_note?: string | null
  pay_reason?: {
    code?: string | null
    text?: string | null
    have?: number | null
    need?: number | null
    also?: (string | { code?: string | null; text?: string | null })[] | null
  } | null
  market_status?: string | null
  /** 0 below the smallest payout, null when that or the views are not known */
  est_payable_usd?: number | null
  /** approved for this post after the fee, null when the marketplace gives none */
  net_usd?: number | null
  campaign_key?: string | null
  /** app data, only in `posts[]` */
  clip_id?: string | null
  ad_label?: 'none' | 'hashtag' | 'platform switch' | 'missing' | null
  job_id?: string | null
  clip_index?: number | null
  editable?: boolean | null
  title?: string | null
  thumb_url?: string | null
  thumb_path?: string | null
  market_views?: number | null
  payout_status?: string | null
  /** made to grow the channel: no campaign and no pay */
  unpaid?: boolean | null
  tried_at?: string | null
  /** only for a post that failed or got lost */
  failure_code?: string | null
  history?: { at?: string; views?: number | null }[] | null
}

/** app data: a clip that is made and not posted */
export interface RawStored {
  clip_id?: string
  title?: string | null
  account?: string | null
  platform?: string | null
  campaign?: string | null
  campaign_key?: string | null
  /** absent from an older bot */
  warmup?: boolean | null
  state?: string
  why?: string | null
  /** app data: null for a ready clip */
  why_code?: string | null
  held_at?: string | null
  made_at?: string | null
  duration_s?: number | null
  job_id?: string | null
  clip_index?: number | null
  editable?: boolean | null
  ad_label?: 'none' | 'hashtag' | 'platform switch' | 'missing' | null
  thumb_url?: string | null
  thumb_path?: string | null
}

export interface RawChecklistRow {
  number?: number
  category?: string
  quote?: string
  reason?: string
  platform?: string | null
}

export interface RawCampaign {
  id?: string
  title?: string
  source?: string
  status?: string
  cpm?: Record<string, number>
  need?: Record<string, number | null> | null
  min_views?: number | null
  max_payout?: number | null
  ready?: number
  posted?: number
  posts?: number
  blocked?: string
  footage?: string
  rejects?: string
  warnings?: string
  requirements?: string
  member_rules?: string
  platforms?: string[]
  rule_links?: { url?: string; status?: string }[]
  /** app data: the bot holds its clips (closed page, no budget, or paused when it was joined); null: not known */
  paused?: boolean | null
  paused_why?: string | null
  /** app data: not open, picked or joined any more; false for a gated one */
  closed?: boolean | null
  /** app data: codes or words, separated by commas */
  gated_why?: string | null
  /** app data: the marketplace's own id, without the bot's prefix */
  market_id?: string | null
  key?: string | null
  url?: string | null
  budget_left?: number | null
  budget_total?: number | null
  budget_spent?: number | null
  budget_read_at?: string | null
  ends_at?: string | null
  /** AD29 of the ops repo: what the profit engine says about the next clip */
  profit?: RawProfit | null
  /** Clipster brief checklist rows published in status.json */
  requirement_checklist?: RawChecklistRow[] | null
  /** User-added own footage links for this campaign when present in status */
  user_sources?: string[] | null
  allowed_sources?: string[] | null
  own_sources?: string[] | null
}

export interface RawProfit {
  rank?: number
  state?: string
  platform?: string
  usd_per_clip?: number
  /** chance that one clip pays anything, 0 to 1 */
  p_paid?: number
  typical_views?: number
  need?: number
  measured?: number
  made?: number
  reason?: string
}

/** one campaign on one account, from the bot's pay rules (PR12 of the ops repo) */
export interface RawExpected {
  /** the campaign's id */
  campaign?: string
  title?: string
  need?: number | null
  need_assumed?: boolean
  expected_usd?: number | null
  /** "paid" or "audience building" */
  purpose?: string
  reason?: string
  ready?: number
  /** ids of the ready clips stored by hand */
  by_hand?: string[]
  /** why the bot does not work on it for this account; empty when it may */
  blocked?: string
}

export interface RawExpectedAccount {
  account?: string
  platform?: string
  settled_posts?: number
  median_views?: number | null
  campaigns?: RawExpected[]
  /** campaigns left out of the list */
  more?: number
}

/** app data */
export interface RawReference {
  url?: string
  title?: string | null
  channel?: string | null
  platform?: string | null
  thumbnail?: string | null
  score?: number | null
  reason?: string | null
  metrics?: { views?: number; followers?: number; perf?: number; [key: string]: unknown } | null
  status?: string | null
  stale?: boolean | null
  created_at?: string | null
}

/** app data */
export interface RawLearned {
  dimension?: string
  arm?: string
  n?: number | null
  /** average of the newest views of its posts */
  views_mean?: number | null
  share?: number | null
  updated_at?: string | null
}

/** app data */
export interface RawChange {
  ts?: string | null
  dimension?: string
  line?: string
  n_obs?: number | null
}

export interface RawPlan {
  account?: string
  platform?: string
  active?: boolean
  action?: string
  reason?: string
  campaign?: string
  clip?: string
  /** app data */
  clip_title?: string | null
  next_slot_at?: string | null
}

export interface AccountReach {
  state: 'likely_shadowbanned' | 'low' | 'ok' | 'unknown'
  median: number | null
  sampled: number
  views: number[]
  reason: string
  suggestions: { code: 'appeal' | 'change_niche' | 'follow_back' | 'pause'; text: string }[]
}

/** app data */
export interface RawAccount {
  account?: string
  platform?: string | null
  /** without the @ */
  handle?: string | null
  url?: string | null
  posts?: number | null
  /** the sum over `views_read` of `posts` */
  views?: number | null
  views_read?: number | null
  views_at?: string | null
  reach?: AccountReach | null
}

export interface RawStatus {
  time?: string
  paused?: boolean
  loop?: { alive?: boolean }
  earnings?: {
    paid_usd?: number | null
    est_usd?: number | null
    /** without warm-ups */
    views?: number | null
    /** app data: the sum over `accounts` */
    views_with_warmups?: number | null
    posts?: number | null
    tracked?: number | null
    last_tracked?: string
  }
  /** app data. Each sum covers only the `_read` of its posts */
  money?: {
    approved_net_usd?: number | null
    approved_posts?: number | null
    approved_posts_read?: number | null
    pending_net_usd?: number | null
    pending_posts?: number | null
    pending_posts_read?: number | null
    /** the oldest read behind the sums */
    synced_at?: string | null
  } | null
  /** app data: honest claimable payout summary and visible per-marketplace rows (PO7) */
  payouts?: {
    claimable_usd?: number | null
    sites?: PayoutRow[] | null
  } | null
  clips?: { ready?: number; unpostable?: number; held?: number; blocked?: number }
  posts_today?: Record<string, number | null> | null
  post_plan?: RawPlan[]
  recent_posts?: RawPost[]
  /** app data: every try to post, failed ones too; without it only the newest 15 are known */
  posts?: RawPost[] | null
  /** oldest posts dropped so that the file stays small */
  posts_omitted?: number | null
  stored_clips?: RawStored[] | null
  stored_clips_omitted?: number | null
  accounts?: RawAccount[] | null
  research?: { references?: RawReference[] | null; learned?: RawLearned[] | null; changes?: RawChange[] | null } | null
  campaigns?: RawCampaign[]
  allowed_sources?: Record<string, string[]> | null
  sources?: Record<string, { live?: number | null } | null> | null
  expected?: RawExpectedAccount[]
  muted?: {
    lane?: string
    status?: string
    error?: string
    sig?: string
    muted_at?: string
    /** app data: the owner stopped it */
    on_purpose?: boolean | null
    /** app data: when it goes on, in plain words */
    until?: string | null
    /** app data: the latest end, when it has one */
    until_at?: string | null
  }[] | null
  /** app data: one entry per account and code; null when the bot could not read its posts */
  needs_you?: { account?: string; platform?: string | null; code?: string; since?: string | null; post_id?: number | null }[] | null
  blocks?: { account?: string; kind?: string; detail?: string; until?: string }[] | null
  /** appeals summary from appeal.status_summary */
  appeals?: RawAppealsSummary | null
  /** app data: what the bot could not read, one line each */
  errors?: string[] | null
}

export interface RawAppealSummaryItem {
  submission_id?: string
  cr_submission_id?: string | null
  campaign_id?: string | null
  campaign_title?: string | null
  account_id?: string | null
  platform?: string | null
  clip_title?: string | null
  post_url?: string | null
  rejection_note?: string | null
  category?: string | null
  state?: string | null
  verdict?: string | null
  reviewer?: string | null
  case_id?: string | null
  org_verified?: boolean | null
  deadline_at?: string | null
  outcome?: string | null
  outcome_reason?: string | null
  next_time?: string | null
  reasons?: string[] | null
  risks?: string[] | null
  missing?: string[] | null
  draft?: string | null
  draft_len?: number | null
  draft_max_chars?: number | null
  file_count?: number | null
  send_attempted_at?: string | null
  sent_at?: string | null
}

export interface RawAppealChange {
  submission_id?: string | null
  campaign_id?: string | null
  account_id?: string | null
  platform?: string | null
  category?: string | null
  action?: string | null
  detail?: string | null
  applied_at?: string | null
  active?: boolean | null
}

export interface RawAppealsSummary {
  mode?: string | null
  about?: string | null
  total?: number | null
  counts?: Record<string, number> | null
  total_sent?: number | null
  sent_today?: number | null
  max_per_day?: number | null
  pending_review?: RawAppealSummaryItem[] | null
  recent?: RawAppealSummaryItem[] | null
  changes?: RawAppealChange[] | null
}

export type DeskAnswer =
  | { ok: true; source: 'published' | 'local'; status: RawStatus }
  | { ok: false; error: string; message: string }

export type EngagementStatus = 'ok' | 'below' | 'unknown'

export type ViewsSort = 'views' | 'newest' | 'earnings' | 'likes' | 'engagement' | 'account'

export interface ViewsRow {
  id: number
  source_id?: string | null
  remote?: boolean
  account: string
  handle: string
  platform: string
  title: string | null
  campaign: string | null
  campaign_key: string | null
  warmup: boolean
  unpaid: boolean
  url: string
  status: string
  posted_at: string | null
  views: number | null
  views_at: string | null
  prev_views: number | null
  views_delta: number | null
  likes: number | null
  comments: number | null
  engagement_pct: number | null
  engagement_likes_only: boolean
  min_engagement_pct: number | null
  min_engagement_source: string | null
  engagement_status: EngagementStatus
  offline: boolean
  read_error: string | null
  read_at: string | null
  need: number | null
  est_usd: number | null
  est_payable_usd: number | null
  net_usd: number | null
  paid_usd: number | null
  earned_usd: number | null
  market_status: string | null
  payout_status: string | null
  submission: string | null
  rejection_note: string | null
  thumb_url: string | null
}

export interface ViewsAccountSummary {
  account: string
  handle: string
  platform: string
  posts: number
  views_read: number
  views: number
  views_at: string | null
  earnings_usd: number
}

export interface ViewsTotals {
  posts: number
  views_read: number
  views: number
  views_at: string | null
  earnings_usd: number
}

export interface ViewsRefreshRowResult {
  status: 'ok' | 'fresh' | 'offline' | 'blocked' | 'failed'
  views: number | null
  prev_views?: number | null
  views_delta?: number | null
  likes: number | null
  comments?: number | null
  read_at: string | null
  offline: boolean
  error: string | null
}

export interface ViewsRefreshState {
  run_id: string | null
  pid: number | null
  running: boolean
  account: string | null
  started_at: string | null
  updated_at: string | null
  finished_at: string | null
  total: number
  checked: number
  updated: number
  skipped_fresh: number
  failed: number
  offline: number
  stopped_reason: string | null
  message: string | null
  results: Record<string, ViewsRefreshRowResult>
}

export interface ViewsListResponse {
  ok: boolean
  code?: string
  error?: string
  posts?: ViewsRow[]
  total?: number
  offset?: number
  limit?: number
  has_more?: boolean
  sort?: ViewsSort
  account?: string | null
  accounts?: ViewsAccountSummary[]
  totals?: ViewsTotals
  refresh?: ViewsRefreshState
}

export interface ViewsRefreshResponse extends Partial<ViewsRefreshState> {
  ok: boolean
  code?: string
  error?: string
  started?: boolean
  already_running?: boolean
}
