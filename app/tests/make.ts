// Made-up data only. Nothing here comes from the real bot.
import * as fc from 'fast-check'
import type { LoopOverview, MarketplaceCampaign, MarketplaceSubmissionRow, ResearchSuggestion } from '../src/types'
import type { Post } from '../src/desk/model'

export const NOW = Date.parse('2026-12-24T12:00:00Z')
export const MIN = 60_000
export const ago = (minutes: number) => new Date(NOW - minutes * MIN).toISOString()

/** everything a broken or careless status file could hold where a number belongs */
export const junk = fc.oneof(
  fc.constantFrom<unknown>(null, undefined, '', '0', '12', '-3', 'many', true, false, {}, [], [5], NaN, Infinity, -Infinity, 0, -1, -0.01, 1e15),
  fc.integer({ min: -1_000_000_000, max: 1_000_000_000 }),
  fc.double({ noNaN: false })
)
/** OP2 as written: finite and not negative, else unknown */
export const wantNum = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null)

export const count = fc.integer({ min: 0, max: 5_000_000 })
export const usd = fc.integer({ min: 0, max: 500_000 }).map(c => c / 100)

export const sub = (o: Partial<MarketplaceSubmissionRow> = {}): MarketplaceSubmissionRow => ({
  id: 's1', campaign_id: 'c1', campaign_title: 'Made Up Show', marketplace: 'vyro', platform: 'youtube',
  post_url: 'https://www.youtube.com/shorts/AAAAAAAAAA1', cr_status: 'pending', marketplace_views: 0, views_to_min: 0,
  accrued_gross_usd: 0, accrued_net_usd: 0, paid_usd: 0, rejection_note: '', submitted_at: ago(600), last_synced_at: '',
  ...o
})

export const campaign = (o: Partial<MarketplaceCampaign> = {}): MarketplaceCampaign => ({
  id: 'c1', source: 'vyro', title: 'Made Up Show', url: 'https://example.com/c1', status: 'open', kind: 'clipping', score: 1,
  gated: false, gate_reasons: [], is_beast_games: false, recommended_preset: 'default', platforms: ['youtube'],
  cpm_by_platform: { youtube: 1 }, us_rates_by_platform: {}, us_zero_platforms: [], us_payable_platforms: ['youtube'],
  min_views: 0, max_payout_per_clip: null, budget_total: null, budget_spent: null, budget_remaining: null, ends_at: null,
  payout_delay_days: null, requires_application: false, required_tags: [], required_mentions: [], min_length_s: null,
  max_length_s: null, source_footage_urls: [], ready_clips_count: 0, submissions_count: 0, brief_summary: '',
  ...o
})

export const overview = (o: Partial<LoopOverview> = {}): LoopOverview => ({
  connected: true, username: 'made_up', last_synced_at: null, linked: [], unlinked: [], clip_library: [],
  report: { pairs: 0, ready: false },
  calibration: { active: { version: 1, constants: {} }, history: [], qualifying_outcomes: 0, recomputable_outcomes: 0, threshold: 10 },
  ...o
})

export const suggestion = (o: Partial<ResearchSuggestion> = {}): ResearchSuggestion => ({
  id: 'r1', campaign_id: 'c1', campaign_title: 'Made Up Show', marketplace: 'vyro', kind: 'reference',
  url: 'https://www.youtube.com/shorts/REFREFREF01', title: 'A reference', channel: 'Someone', thumbnail: '', score: 1, reason: 'why',
  moments: [], metrics: {}, related_source_url: null, status: 'new', stale: false, created_at: ago(100), updated_at: ago(100),
  ...o
})

export const row = (o: Partial<Post> = {}): Post => ({
  id: 'p', account: 'acct-a', platform: 'youtube', title: null, campaign: null, campaignKey: null, warmup: false, clipId: null, state: 'unknown', reason: null, raw: null, unpaid: false, triedAt: null, heldAt: null,
  views: null, viewsAt: null, postedAt: null, estimate: null, need: null, needExact: false, rate: null, marketViews: null,
  net: null, paid: null, trend: [], job: null, url: null, thumb: null,
  ...o
})

export const fileUrl = (p: string) => `asset://${p}`
