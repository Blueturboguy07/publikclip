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
  posted_at?: string
  submission?: string | null
  views?: number | null
  views_at?: string | null
  est_usd?: number | null
  paid_usd?: number | null
  need?: number | null
  min_views?: number | null
  error?: string
  /** app data */
  warmup?: boolean | null
  rejection_note?: string | null
  market_status?: string | null
  /** 0 below the smallest payout, null when that or the views are not known */
  est_payable_usd?: number | null
  /** approved for this post after the fee, null when the marketplace gives none */
  net_usd?: number | null
  campaign_key?: string | null
  /** app data, only in `posts[]` */
  clip_id?: string | null
  job_id?: string | null
  clip_index?: number | null
  editable?: boolean | null
  title?: string | null
  thumb_url?: string | null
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
  job_id?: string | null
  clip_index?: number | null
  editable?: boolean | null
  thumb_url?: string | null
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
  budget_total?: number | null
  budget_spent?: number | null
  budget_read_at?: string | null
  ends_at?: string | null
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
  /** app data: what the bot could not read, one line each */
  errors?: string[] | null
}

export type DeskAnswer =
  | { ok: true; source: 'published' | 'local'; status: RawStatus }
  | { ok: false; error: string; message: string }
