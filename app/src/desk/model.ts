import type { PayoutRow } from '../types'
// What the numbers of the posting bot mean. Pure functions, no clock and no
// network: `now` is always passed in. Each rule has an id in docs/INVARIANTS.md.
import { accountName } from './accounts'
import { problemsOf } from './problems'
import type { RawPlan, RawPost, RawStatus } from './types'

export type PostState =
  | 'pending'
  | 'approved'
  | 'paid'
  | 'rejected'
  | 'not_submitted'
  | 'warmup'
  | 'unpaid'
  | 'no_campaign'
  | 'posting'
  | 'unconfirmed'
  | 'lost'
  | 'failed'
  | 'unknown'
/** a clip that is not posted: ready for the bot, held back, never to be posted, or made in this app */
export type StoredState = 'ready' | 'waiting' | 'held' | 'blocked' | 'made'

export interface Post {
  id: string
  account: string
  platform: string
  title: string | null
  campaign: string | null
  campaignKey: string | null
  /** a clip that only warms the account up: no campaign and no pay */
  warmup: boolean
  /** made to grow the channel: no campaign and no pay (OP22) */
  unpaid: boolean
  /** the bot's clip, to tell two tries of one clip */
  clipId: string | null
  state: PostState | StoredState
  /** why it was rejected or is held back */
  reason: string | null
  payReason?: { code: string | null; text: string; have: number | null; need: number | null; also: string[] }
  /** it waits for an account that cannot take it: another one has to be chosen */
  needsAccount?: boolean
  /** what the bot sent, when `reason` says it in plain words (OP16) */
  raw: string | null
  views: number | null
  viewsAt: string | null
  duration?: number | null
  likes?: number | null
  comments?: number | null
  engagement?: number | null
  engagementLikesOnly?: boolean
  earned?: number | null
  postedAt: string | null
  /** when the bot tried to post it */
  triedAt: string | null
  /** when the hold on a stored clip was written */
  heldAt: string | null
  estimate: number | null
  need: number | null
  /** false: only the campaign's stated minimum is known, the smallest payout may ask for more */
  needExact: boolean
  rate: number | null
  /** views the marketplace counts */
  marketViews: number | null
  /** approved by the marketplace for this post, after its fee (OP19) */
  net: number | null
  /** paid out for this post */
  paid: number | null
  /** oldest first */
  trend: { at: string; views: number }[]
  /** the publikclip job and clip, for the editor */
  job: { id: string; clip: number } | null
  /** false when the bot says the source job folder is gone */
  editable: boolean | null
  url: string | null
  thumb: string | null
  thumbFallbacks?: string[]
  clipThumbPath?: string
  adLabel?: string | null
}

export interface Next {
  posting: boolean
  /** the time of the next slot, when the bot sends it */
  at: string | null
  /** the clip or campaign that goes there */
  clip: string | null
  /** what stands in the way; null when the account only waits for its time */
  why: string | null
}

export interface Lane {
  account: string
  name: string
  platform: string
  today: number | null
  views: Views
  /** oldest first: the newest post sits next to "now" */
  posts: Post[]
  next: Next
}

/** a view count and how many posts it covers */
export interface Views {
  total: number | null
  read: number | null
  posts: number | null
}

/** a sum of money and how many of its posts the marketplace was read for */
export interface Cover {
  read: number
  posts: number
}

/** One stop of the bot, in words for someone who does not program (OP11). */
export interface Need {
  id: string
  /** what stopped */
  title: string
  /** what the owner does, null when nothing */
  act: string | null
  /** what happens next */
  next: string
  /** the bot's own words, for whoever repairs it */
  raw: string | null
}

export interface Desk {
  at: string | null
  stale: boolean
  running: boolean | null
  money: {
    paid: number | null
    approved: number | null
    pending: number | null
    /** null when the bot does not say what the sums cover */
    approvedOf: Cover | null
    pendingOf: Cover | null
    /** when the marketplaces were read, the oldest one */
    at: string | null
    /** only posts that reach the smallest payout; null until that is known for every post (OP3) */
    estimate: number | null
    estimatePosts: number
    /** posts with money attached whose smallest payout or views are not known, so left out */
    estimateLeftOut: number
    /** posts in the sum whose minimum is not known */
    estimateNoMin: number
    /** posts the estimate is about, dropped ones too; null when the bot sent no list */
    estimateWaiting: number | null
  }
  /** PO7 / UX502: honest payout claim summary from app data */
  payouts: {
    claimable: number | null
    sites: PayoutRow[]
  }
  /** `withWarmups` is the sum over the accounts (CL5) */
  views: { total: number | null; withWarmups: number | null; read: number | null; posts: number | null; at: string | null; old: boolean }
  clips: { ready: number | null; held: number | null }
  /** false when the bot does not send the times of the next posts at all */
  timesSent: boolean
  /** false when the plan holds no time, clip or reason: then nothing is drawn for the next posts (OP10) */
  planned: boolean
  lanes: Lane[]
  needs: Need[]
  /** faults of the bot that ask nothing of the owner (OP24) */
  problems: Need[]
  /** what the owner stopped on purpose, one line each (OS7) */
  resting: string[]
  /** false when the status does not say whether anything is blocked or stopped */
  needsKnown: boolean
}

/** OP7: the bot publishes every few minutes, so half an hour of silence is news. */
export const STALE_AFTER_MIN = 30
/** OP7: views are read every 6 hours; two missed reads make them old. */
export const VIEWS_OLD_AFTER_MIN = 12 * 60

/** OP2: a number that is absent, not finite or negative is unknown, never 0. */
export const num = (v: unknown): number | null =>
  typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null

export const text = (v: unknown): string | null => (typeof v === 'string' && v.trim() !== '' ? v.trim() : null)

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v)

/** Only the objects of a list. Null stays null ("could not read it"), any other type counts as absent. */
function listOf<T>(v: T[] | null | undefined): T[] | null | undefined {
  if (Array.isArray(v)) return v.filter(isObj)
  return v === null ? null : undefined
}

/** What a table says for a word of the bot. A plain look-up would also find "constructor". */
export const lookup = <T,>(table: Record<string, T>, key: unknown): T | undefined =>
  typeof key === 'string' && Object.hasOwn(table, key) ? table[key] : undefined

/** OP2: a list of the wrong type counts as absent, so it can never stop a screen. Running it twice changes nothing. */
export function clean(s: RawStatus): RawStatus {
  const posts = (list: RawStatus['posts']) => listOf(list)?.map((p) => ({ ...p, history: listOf(p.history) }))
  const out: RawStatus = {
    ...s,
    posts: posts(s.posts) ?? listOf(s.posts),
    recent_posts: posts(s.recent_posts),
    post_plan: listOf(s.post_plan) ?? undefined,
    stored_clips: listOf(s.stored_clips),
    accounts: listOf(s.accounts),
    campaigns: listOf(s.campaigns)?.map((c) => ({
      ...c,
      cpm: isObj(c.cpm) ? c.cpm : undefined,
      need: isObj(c.need) ? c.need : undefined,
      platforms: Array.isArray(c.platforms) ? c.platforms.filter((p) => text(p)) : undefined,
      rule_links: listOf(c.rule_links) ?? undefined
    })),
    expected: listOf(s.expected)?.map((a) => ({ ...a, campaigns: listOf(a.campaigns) ?? undefined })),
    needs_you: listOf(s.needs_you),
    muted: listOf(s.muted),
    blocks: listOf(s.blocks),
    posts_today: isObj(s.posts_today) ? s.posts_today : s.posts_today === null ? null : undefined
  }
  if (isObj(s.research)) {
    out.research = { ...s.research, references: listOf(s.research.references), learned: listOf(s.research.learned), changes: listOf(s.research.changes) }
  } else if (s.research !== null) out.research = undefined
  return out
}

/** OP7: minutes since `iso`; null when it is missing, unreadable or more than 5 minutes ahead of the clock. */
export function ageMinutes(iso: string | null | undefined, now: number): number | null {
  const t = iso ? Date.parse(iso) : NaN
  if (!Number.isFinite(t)) return null
  const mins = (now - t) / 60_000
  return mins < -5 ? null : Math.max(0, mins)
}

const WARM = /^warm-up(?:: |$)/

/** OP15: posts and stored clips that only warm an account up. The bot writes the person into the campaign field. */
export const isWarmup = (p: { warmup?: boolean | null; campaign?: string | null }) => p.warmup === true || WARM.test(text(p.campaign) ?? '')

/** OP22 */
const isUnpaid = (p: RawPost) => p.unpaid === true && !isWarmup(p)

/** OP16: a post that is not known to be online */
const DELIVERY: Record<string, PostState> = { pending: 'posting', unknown: 'unconfirmed', lost: 'lost', failed: 'failed', failed_safe: 'failed' }

/** OP5: a literal "none" says that there is nothing. */
const said = (v: unknown): string | null => (text(v)?.toLowerCase() === 'none' ? null : text(v))

/** OP5 */
export function postState(p: RawPost): PostState {
  const market = text(p.market_status)?.toLowerCase()
  const own = text(p.submission)?.toLowerCase()
  const delivery = lookup(DELIVERY, text(p.status)?.toLowerCase())
  if (delivery === 'failed') return delivery
  if (own === 'paid' || /^(paid|completed?)$/.test(text(p.payout_status)?.toLowerCase() ?? '')) return 'paid'
  if (market === 'rejected' || own === 'rejected') return 'rejected'
  if (market === 'missing_on_cr') return 'unknown'
  if (market === 'approved' || own === 'approved') return 'approved'
  if (own === 'submitted') return 'pending'
  if (delivery) return delivery
  if (own === 'expired') return 'not_submitted'
  if (isWarmup(p)) return 'warmup'
  if (isUnpaid(p)) return 'unpaid'
  if (own === 'not needed') return 'no_campaign'
  if (own === 'none') return text(p.campaign) ? 'not_submitted' : 'no_campaign'
  return 'unknown'
}

const FAILURE_WORDS: Record<string, string> = {
  security_check: 'The platform asked for a security check',
  login_required: 'The account was signed out',
  action_blocked: 'The platform limited this account',
  copyright: 'Stopped because of a copyright notice',
  interrupted: 'The upload was interrupted',
  bot_fault: 'A fault in the bot stopped it',
  page_step_failed: 'The upload page did not work as expected'
}

/** OP16: why a try did not work, in plain words; null when the text is good enough as sent */
function plainError(p: RawPost, state: PostState): string | null {
  if (state !== 'failed' && state !== 'lost' && state !== 'unconfirmed') return null
  const known = lookup(FAILURE_WORDS, p.failure_code)
  if (known) return known
  const error = said(p.error)
  if (!error || state !== 'failed') return null
  if (/^blocked: login_required/.test(error)) return FAILURE_WORDS.login_required
  if (/^blocked: challenge/.test(error)) return FAILURE_WORDS.security_check
  return /^(step failed|\w*Error:)/.test(error) ? FAILURE_WORDS.page_step_failed : null
}

/** OP5: why the bot gave up on submitting a post */
function whyExpired(p: RawPost): string | null {
  const ref = text(p.submission_ref) ?? ''
  if (ref.startsWith('older than ')) return 'Not submitted in time'
  return ref.startsWith('required sound missing') ? 'Wants a set sound on the clip' : null
}

/** OP20: a waiting post that has not reached the views it needs. */
export const isShort = (p: Post) => !p.warmup && !p.unpaid && (p.state === 'pending' || p.state === 'approved') && p.views !== null && p.need !== null && p.views < p.need

/** OP6: a stored minimum of 0 means the site states none, so it is unknown and not "no minimum". */
export function needOf(p: RawPost): number | null {
  const n = num(p.need) ?? num(p.min_views)
  return n ? n : null
}

const rawSettled = (p: RawPost, state = postState(p)): boolean =>
  state === 'approved' || state === 'paid' || (num(p.net_usd) ?? 0) > 0 || (num(p.paid_usd) ?? 0) > 0

/** OP12, OP15, OP22, OP25 */
export function postEstimate(p: RawPost): number | null {
  if (isWarmup(p) || isUnpaid(p)) return null
  const state = postState(p)
  if (state !== 'pending' || rawSettled(p, state)) return null
  const views = num(p.views)
  if (views === null) return null
  // the bot's own figure knows the smallest payout and the rate per country
  if (p.est_payable_usd !== undefined) return num(p.est_payable_usd)
  const need = needOf(p)
  if (need === null) return null
  if (views < need) return 0
  // reaching the stated minimum is not enough: the smallest payout may ask for more
  return num(p.need) ? num(p.est_usd) : null
}

/** OP25: a marketplace approved or paid this post, so its own amount stands and no estimate. An amount of 0 approves nothing. */
export const isSettled = (p: Post) => p.state === 'approved' || p.state === 'paid' || (p.net ?? 0) > 0 || (p.paid ?? 0) > 0

export interface Estimate {
  sum: number | null
  reached: number
  leftOut: number
  /** posts in the sum whose minimum is not known */
  noMin: number
  /** posts it is about, dropped ones too; null without a list */
  waiting: number | null
}

/** OP3: the sum over every waiting post. Posts without an estimate and dropped posts are left out and counted. */
export function estimateOf(posts: RawPost[] | null | undefined, dropped = 0): Estimate {
  const all = listOf(posts)
  if (!all) return { sum: null, reached: 0, leftOut: 0, noMin: 0, waiting: null }
  const mine = all.filter((p) => {
    if (isWarmup(p) || isUnpaid(p)) return false
    const state = postState(p)
    return state === 'pending' && !rawSettled(p, state)
  })
  const known = mine.flatMap((p) => {
    const est = postEstimate(p)
    return est === null ? [] : [{ est, min: needOf(p) }]
  })
  const waiting = mine.length + dropped
  const sent = all.some((p) => p.need !== undefined || p.est_payable_usd !== undefined)
  return {
    // posts that are all unknown add up to unknown, not to 0
    sum: waiting === 0 ? 0 : sent && known.length > 0 ? known.reduce((n, k) => n + k.est, 0) : null,
    reached: known.filter((k) => k.est > 0).length,
    leftOut: waiting - known.length,
    noMin: known.filter((k) => k.min === null).length,
    waiting
  }
}

/** OS10: the id of a YouTube address, only in YouTube's exact form */
export function videoId(url: unknown): string | null {
  try {
    const u = new URL(httpsOnly(url) ?? '')
    const host = u.hostname.replace(/^(www|m)\./, '')
    const path = u.pathname.replace(/\/$/, '')
    const id =
      host === 'youtu.be' ? path.slice(1) : host !== 'youtube.com' ? null : path === '/watch' ? u.searchParams.get('v') : path.startsWith('/shorts/') ? path.slice(8) : null
    return id && /^[A-Za-z0-9_-]{11}$/.test(id) ? id : null
  } catch {
    return null
  }
}

export function youtubeThumb(url: unknown): string | null {
  const id = videoId(url)
  return id ? `https://i.ytimg.com/vi/${id}/oardefault.jpg` : null
}

export const httpsOnly = (v: unknown): string | null => (text(v)?.startsWith('https://') ? text(v) : null)

/** OS10: the only host that is asked for pictures of posts and stored clips. */
export function pictureOf(v: unknown): string | null {
  try {
    const u = new URL(httpsOnly(v) ?? '')
    return u.origin === 'https://i.ytimg.com' ? u.href : null
  } catch {
    return null
  }
}

export function jobOf(id: unknown, clip: unknown): Post['job'] {
  const job = text(id)
  const n = num(clip)
  return job && n !== null && Number.isInteger(n) ? { id: job, clip: n } : null
}

export function toPost(p: RawPost, status: RawStatus, i: number): Post {
  const platform = text(p.platform)?.toLowerCase() ?? ''
  const warmup = isWarmup(p)
  const unpaid = isUnpaid(p)
  const campaign = warmup || unpaid ? null : text(p.campaign)
  const url = text(p.url)
  const thumb = pictureOf(p.thumb_url)
  const youtube = youtubeThumb(url)
  const clipThumbPath = text(p.thumb_path)
  const payReason = p.pay_reason
  const payText = text(payReason?.text)
  const key = warmup || unpaid ? null : text(p.campaign_key)
  const state = postState(p)
  const plain = said(p.rejection_note) ? null : plainError(p, state)
  const matches = (listOf(status.campaigns) ?? []).filter((c) => (key ? c.key === key : campaign && c.title === campaign))
  return {
    id: String(p.id ?? url ?? i),
    account: text(p.account) ?? 'unknown',
    platform,
    title: text(p.title),
    campaign,
    campaignKey: key,
    warmup,
    unpaid,
    clipId: text(p.clip_id),
    state,
    reason:
      said(p.rejection_note) ??
      plain ??
      (state === 'not_submitted' && text(p.submission)?.toLowerCase() === 'expired' ? whyExpired(p) : null) ??
      (state === 'failed' || state === 'lost' || state === 'unconfirmed' ? said(p.error) : null) ??
      (text(p.market_status) === 'missing_on_cr' ? 'The marketplace does not list it any more' : null),
    payReason: payText && payReason ? {
      code: text(payReason.code)?.toLowerCase() ?? null,
      text: payText,
      have: num(payReason.have),
      need: num(payReason.need),
      also: Array.isArray(payReason.also) ? payReason.also.flatMap((entry) => text(typeof entry === 'string' ? entry : entry?.text) ?? []) : []
    } : undefined,
    raw: plain && said(p.error),
    views: num(p.views),
    viewsAt: num(p.views) === null ? null : text(p.views_at),
    duration: num(p.duration_s) || null,
    likes: num(p.likes),
    comments: num(p.comments),
    engagement: num(p.engagement_pct),
    engagementLikesOnly: p.engagement_likes_only === true,
    earned: num(p.earned_usd),
    postedAt: text(p.posted_at),
    triedAt: text(p.tried_at),
    heldAt: null,
    estimate: postEstimate(p),
    need: needOf(p),
    needExact: num(p.need) ? true : false,
    marketViews: num(p.market_views),
    net: num(p.net_usd),
    // the table stores 0 until something is paid
    paid: num(p.paid_usd) || (state === 'paid' ? num(p.paid_usd) : null),
    trend: (listOf(p.history) ?? [])
      .flatMap((h) => (num(h.views) !== null && Number.isFinite(Date.parse(h.at ?? '')) ? [{ at: h.at!, views: num(h.views)! }] : []))
      .sort((a, b) => Date.parse(a.at) - Date.parse(b.at)),
    job: jobOf(p.job_id, p.clip_index),
    editable: typeof p.editable === 'boolean' ? p.editable : null,
    adLabel: text(p.ad_label),
    // two campaigns can share a title: then the rate is not known from here
    rate: matches.length === 1 ? num(matches[0].cpm?.[platform]) : null,
    url: httpsOnly(url),
    thumb: thumb ?? youtube,
    ...(clipThumbPath ? { clipThumbPath } : {}),
    thumbFallbacks: thumb && youtube && thumb !== youtube ? [youtube] : undefined
  }
}

/** OP10: the bot's reason for an empty slot in plain words. An unknown reason is shown as the bot wrote it. */
export function plainReason(reason: string | null | undefined): string {
  const r = text(reason)
  if (!r) return 'No reason given'
  if (r === 'PAUSE file present') return 'Posting is paused'
  if (r === 'machine-wide post gap') return 'Waiting for the gap between two posts'
  if (r === 'inactive') return 'Account is switched off'
  if (r === 'has an unresolved unknown post') return 'Last post is unconfirmed'
  if (r === 'no pacing slot') return 'Waiting for its next time slot'
  const held = /^no eligible clip: no ready clip for this account(?: \((\d+) held: campaign paused\))?$/.exec(r)
  if (held) return held[1] ? `No clip ready. ${held[1]} held, campaign paused` : 'No clip ready'
  const none = /^no eligible clip: no ready clip for this account \((.+)\)$/.exec(r)
  if (none) return `No clip ready. ${none[1]}`
  if (r.startsWith('no eligible clip: no ready clips left')) return 'No clips left'
  return r.replace(/^no eligible clip: /, 'No clip fits: ').replace(/^no pacing slot: /, '')
}

/** UX88: a caption check's code in plain words. A sentence, or a code not known here, is shown as sent. */
export function plainCaptionProblem(problem: string): string {
  const [, code, rest] = /^([a-z_]+)(?::(.*))?$/s.exec(problem.trim()) ?? []
  const what = rest?.trim() ?? ''
  switch (code) {
    case 'meta_prompt_leak': return `Reword "${what}". It sounds like AI notes.`
    case 'speaker_code': return `Replace "${what}" with a name.`
    case 'music_phrase_on_non_music_campaign': return `Remove "${what}". This is not a music campaign.`
    case 'music_hashtag_on_non_music_campaign': return `Remove ${what}. This is not a music campaign.`
    case 'music_mode_on_non_music_campaign': return 'Music style does not fit this campaign.'
    case 'missing_required_tag': return `Add ${what}. The campaign requires it.`
    case 'missing_required_mention': return `Mention ${what}. The campaign requires it.`
    case 'duration_below_min': return `Clip is too short (${what.replace('<', ', minimum ')}).`
    case 'duration_above_max': return `Clip is too long (${what.replace('>', ', maximum ')}).`
    case 'non_vertical_aspect_ratio': return `Clip is not vertical (${what}).`
    default: return problem
  }
}

/** OP10: reasons that only mean "its time has not come". All of them; any other reason is drawn. */
const WAITING = /^(no pacing slot|machine-wide post gap|outside active hours)/

const readable = (iso: unknown) => (Number.isFinite(Date.parse(text(iso) ?? '')) ? text(iso) : null)

/** OP10: a plan row that says something about the next post */
function saysNext(p: RawPlan): boolean {
  const reason = text(p.reason)
  if (p.action === 'would_post' || p.active === false) return true
  if (readable(p.next_slot_at) || text(p.clip_title) || text(p.campaign)) return true
  return p.next_slot_at === null || (reason !== null && !WAITING.test(reason))
}

function toNext(plan: RawPlan | undefined): Next {
  if (!plan) return { posting: false, at: null, clip: null, why: 'Not in the plan' }
  const at = readable(plan.next_slot_at)
  const what = text(plan.clip_title) ?? text(plan.campaign)
  const clip = what?.replace(WARM, 'Warm-up: ') ?? null
  if (plan.action === 'would_post') return { posting: true, at, clip: clip ?? 'A clip is ready', why: null }
  if (plan.active === false) return { posting: false, at: null, clip: null, why: 'Account is switched off' }
  const reason = text(plan.reason)
  if (reason?.startsWith('no eligible clip')) return { posting: false, at: null, clip: null, why: plainReason(reason) }
  if (reason && !WAITING.test(reason)) return { posting: false, at, clip, why: plainReason(reason) }
  // null and not absent: the bot has set no time, for example because it has not drawn one
  if (plan.next_slot_at === null) return { posting: false, at, clip, why: 'Not set yet' }
  return { posting: false, at, clip, why: reason ? null : plainReason(null) }
}

/** Every post the status knows: the full list when it is sent, else the newest 15. */
export const allPosts = (status: RawStatus): Post[] =>
  (listOf(status.posts) ?? listOf(status.recent_posts) ?? []).map((p, i) => toPost(p, status, i))

/** CL5: the bot's own total for an account, never added up from the posts shown. */
export function accountViews(account: string, status: RawStatus | null): Views {
  const a = listOf(status?.accounts)?.find((x) => x.account === account)
  return { total: num(a?.views), read: num(a?.views_read), posts: num(a?.posts) }
}

/** OP17: "14 of 16 posts read", only while some are missing. */
export const partWords = (c: { read: number | null; posts: number | null } | null): string | null =>
  c && c.read !== null && c.posts !== null && c.read < c.posts ? `${fmtCount(c.read)} of ${plural(c.posts, 'post')} read` : null

function coverOf(posts: unknown, read: unknown): Cover | null {
  const p = num(posts)
  const r = num(read)
  return p === null || r === null ? null : { posts: p, read: r }
}

/** OP16: the time a post is dated by */
export const whenOf = (p: Pick<Post, 'postedAt' | 'triedAt'>): string | null => p.postedAt ?? p.triedAt

/** OP9: oldest first; posts without a readable time come last, in the order they were sent. */
function byTime(a: Post, b: Post): number {
  const x = Date.parse(whenOf(a) ?? '')
  const y = Date.parse(whenOf(b) ?? '')
  if (Number.isNaN(x) || Number.isNaN(y)) return Number(Number.isNaN(x)) - Number(Number.isNaN(y))
  return x - y
}

/** OS4: the newest `n`, newest last. Posts without a readable time only fill places that are left. */
export function newest(posts: Post[], n: number): Post[] {
  const dated = posts.filter((p) => readable(whenOf(p))).sort(byTime).slice(-n)
  const rest = posts.filter((p) => !readable(whenOf(p))).slice(0, n - dated.length)
  return [...rest, ...dated]
}

/** OP8: the bot lists only accounts that posted, so an account that a present list does not name has 0. */
function todayOf(account: string, status: RawStatus): number | null {
  if (!isObj(status.posts_today)) return null
  return Object.hasOwn(status.posts_today, account) ? num(status.posts_today[account]) : 0
}

/** OP9: every account the status names anywhere, in the order of the post plan. */
function lanes(status: RawStatus): Lane[] {
  const plans = (status.post_plan ?? []).filter((p) => text(p.account))
  const posts = allPosts(status)
  // a failed try never went online: its clip is in Clips
  const online = posts.filter((p) => p.state !== 'failed')
  const names = new Set([
    ...plans.map((p) => p.account!),
    ...Object.keys(status.posts_today ?? {}),
    ...posts.map((p) => p.account)
  ])
  return [...names].map((account) => {
    const plan = plans.find((p) => p.account === account)
    const own = online.filter((p) => p.account === account).sort(byTime)
    return {
      account,
      name: accountName(account, status),
      platform: text(plan?.platform)?.toLowerCase() ?? own[0]?.platform ?? '',
      today: todayOf(account, status),
      views: accountViews(account, status),
      posts: own,
      next: toNext(plan)
    }
  })
}

/** what stopped, and what goes on meanwhile */
const LANE_WORDS: Record<string, [string, string]> = {
  render: ['Making new clips', 'Clips that are already made are still posted.'],
  post: ['Posting', 'Nothing goes online until it is repaired.'],
  submit: ['Submitting clips to campaigns', 'Posting goes on, but new posts earn nothing until it is repaired.'],
  track: ['Reading view counts', 'Posting goes on, the view counts here get old.'],
  scout: ['Looking for new campaigns', 'The campaigns it already has go on.'],
  fetch: ['Downloading footage', 'Clips that are already made are still posted.']
}

const BLOCK_WORDS: Record<string, [string, string]> = {
  login_required: ['is signed out', 'Sign in to this account on the PC'],
  captcha: ['is asked to prove it is human', 'Solve the check in the browser on the PC'],
  challenge: ['is asked to confirm who it is', 'Confirm it in the browser on the PC'],
  action_block: ['was limited by the platform', ''],
  not_connected: ['is not linked to Content Rewards', 'Link this account in Content Rewards']
}

/** OP11: `needs_you[].code` in words, and the kinds of `blocks` that say the same */
const CODE_WORDS: Record<string, { words: [string, string]; same: string[] }> = {
  login_required: { words: BLOCK_WORDS.login_required, same: ['login_required'] },
  security_check: { words: ['is asked for a security check', 'Do the check in the browser on the PC'], same: ['captcha', 'challenge'] },
  action_blocked: { words: BLOCK_WORDS.action_block, same: ['action_block'] }
}
const STOPPED: [string, string] = ['was stopped', 'Look at this account on the PC']

/**
 * OP11: stops the owner made. An older bot does not send `muted[].on_purpose`: for it this one stop is named by its
 * signature and exact time. No other stop can match, and a bot that sends the field is always believed.
 */
const ON_PURPOSE = [{ sig: '2a87cd64c39d', at: '2027-01-31T23:51:08+00:00' }]

type Mute = NonNullable<RawStatus['muted']>[number]

/** the listed stop, only for a bot that does not send `on_purpose` */
const listed = (m: Mute) => (m.on_purpose === undefined ? ON_PURPOSE.find((k) => k.sig === m.sig && k.at === m.muted_at) : undefined)
const onPurpose = (m: Mute) => m.on_purpose === true || listed(m) !== undefined
const laneWords = (m: Mute) => lookup(LANE_WORDS, m.lane) ?? ['One step of the bot', 'The other steps go on.']

/** OS7 */
const resting = (status: RawStatus): string[] =>
  (status.muted ?? []).filter((m) => m.status === 'needs_owner' && onPurpose(m)).map((m) => `${laneWords(m)[0]}: stopped on purpose`)

/** OP11: the bot's own words for when a stop ends, in plain ones */
const UNTIL: Record<string, string> = {
  'new bot code is installed': 'after the next update',
  'new bot code is installed, or at the latest at its end time': 'after the next update',
  'new bot code is installed, or a few hours have passed': 'after the next update, or in a few hours',
  'someone lifts it by hand, or a day has passed since the last automatic tries': 'when someone restarts it, or a day after the last automatic try'
}

/** OP11 */
function startsAgain(until: string | null, end: string | null, now: number): string | null {
  if (end && Date.parse(end) <= now) return `Should have started again ${fmtDay(end, now)}.`
  const when = until && (lookup(UNTIL, until) ?? (/^new bot code is installed, or /.test(until) ? until.replace(/^new bot code is installed, or /, 'after the next update, or when ') : `when ${until}`))
  if (!when && !end) return null
  return `Starts again ${[when, end && `${fmtDay(end, now)} at the latest`].filter(Boolean).join(', or ')}.`
}

/** How the newest read went: `first` while no read since the start has ended. */
export type Phase = 'first' | 'failed' | 'ok'

/** OP23: one, many, and what it means for the figures on screen */
const UNREAD_WORDS: Record<string, [string, string, string, string]> = {
  metrics: ['view count', 'view counts', 'The views shown here leave it out.', 'The views shown here leave them out.'],
  campaigns: ['campaign', 'campaigns', 'It is missing from this app until the bot can read it again.', 'They are missing from this app until the bot can read them again.'],
  submissions: ['payout', 'payouts', 'Paid out may be higher than shown here.', 'Paid out may be higher than shown here.']
}

/** OP23: rows of the bot's own data that it had to leave out */
function unreadable(errors: unknown): Need[] {
  const lines = (Array.isArray(errors) ? errors : []).flatMap((e) => text(e) ?? []).filter((e) => e.startsWith('unreadable data:'))
  return lines.map((raw, i) => {
    const [, table, count] = /^unreadable data: (\w+): (\d+) /.exec(raw) ?? []
    const words = lookup(UNREAD_WORDS, table)
    const n = Number(count)
    const known = words && n >= 1
    return {
      id: `unreadable:${i}`,
      title: known ? `${fmtCount(n)} ${words[n === 1 ? 0 : 1]} could not be read` : "Some of the bot's data could not be read",
      act: null,
      next: known ? words[n === 1 ? 2 : 3] : 'Some figures here may be incomplete.',
      raw
    }
  })
}

/** OP11, OS2: numbers kept from an earlier read do not show that the bot is quiet, only a read that worked does. */
function needs(status: RawStatus, stale: boolean, phase: Phase, now: number): Need[] {
  const out: Need[] = []
  if (stale && phase === 'failed') {
    out.push({
      id: 'unread',
      title: 'The bot cannot be read right now',
      act: 'Read the line on top and try again',
      next: 'Whether the bot still runs is not known from here.',
      raw: null
    })
  } else if (stale && phase === 'ok') {
    out.push({
      id: 'stale',
      title: 'The bot has gone quiet',
      act: 'Check that the PC is on and online',
      next: 'This screen fills again by itself once the PC answers.',
      raw: null
    })
  } else if (!stale && status.loop?.alive === false) {
    out.push({
      id: 'loop',
      title: 'The bot is not running',
      act: 'Start the bot on the PC',
      next: 'The PC is on, but nothing is posted until the bot runs.',
      raw: null
    })
  }
  if (status.paused === true) {
    out.push({
      id: 'paused',
      title: 'The bot is paused',
      act: 'Remove the pause on the PC when it should go on',
      next: 'Nothing is posted or submitted until then.',
      raw: null
    })
  }
  for (const b of status.blocks ?? []) {
    const who = text(b.account)
    const [what, act] = lookup(BLOCK_WORDS, b.kind) ?? STOPPED
    const until = text(b.until)
    out.push({
      id: `block:${who}:${b.kind}`,
      title: `${who ? accountName(who, status) : 'An account'} ${what}`,
      act: act || null,
      next: until ? `The bot tries it again ${fmtDay(until, now)}. Other accounts go on.` : 'Other accounts go on.',
      raw: text(b.detail)
    })
  }
  for (const n of status.needs_you ?? []) {
    const who = text(n.account)
    const known = lookup(CODE_WORDS, n.code)
    const id = `account:${who}:${n.code}`
    const [what, act] = known?.words ?? STOPPED
    const title = `${who ? accountName(who, status) : 'An account'} ${what}`
    const twice = (status.blocks ?? []).some((b) => text(b.account) === who && b.kind !== undefined && (known?.same ?? [n.code]).includes(b.kind))
    if (twice || out.some((o) => o.id === id || (who && o.title === title))) continue
    const since = readable(n.since)
    out.push({
      id,
      title,
      act: act || null,
      next: `${since ? `Since ${fmtDay(since, now)}. ` : ''}Other accounts go on.`,
      raw: null
    })
  }
  for (const [i, m] of (status.muted ?? []).entries()) {
    if (m.status !== 'needs_owner' || onPurpose(m)) continue
    const [what, meanwhile] = laneWords(m)
    out.push({
      id: `muted:${i}`,
      title: `${what} has stopped`,
      act:
        m.on_purpose === null
          ? 'The bot could not fix this itself. Ask for a repair, unless you stopped it'
          : 'The bot could not fix this itself. Ask for a repair',
      next: [startsAgain(text(m.until), readable(m.until_at), now), meanwhile].filter(Boolean).join(' '),
      raw: text(m.error)
    })
  }
  return [...out, ...problemsOf(status.errors).act, ...unreadable(status.errors)]
}

/** OP18: the ready clips the list names; the count of an older bot also holds clips of paused campaigns. */
function readyClips(status: RawStatus): number | null {
  if (!status.stored_clips || status.stored_clips_omitted) return num(status.clips?.ready)
  return status.stored_clips.filter((c) => c.state === 'ready').length
}

export function toDesk(raw: RawStatus, now: number, phase: Phase = 'ok'): Desk {
  const status = clean(raw)
  const age = ageMinutes(status.time, now)
  const stale = age === null || age > STALE_AFTER_MIN
  const e = status.earnings ?? {}
  const est = estimateOf(status.posts, num(status.posts_omitted) ?? 0)
  const viewsAge = ageMinutes(e.last_tracked, now)
  return {
    at: text(status.time),
    stale,
    running: typeof status.loop?.alive === 'boolean' ? status.loop.alive : null,
    // OP1: four separate figures. Nothing here is ever added to anything else.
    money: {
      paid: num(e.paid_usd),
      approved: num(status.money?.approved_net_usd),
      pending: num(status.money?.pending_net_usd),
      approvedOf: coverOf(status.money?.approved_posts, status.money?.approved_posts_read),
      pendingOf: coverOf(status.money?.pending_posts, status.money?.pending_posts_read),
      at: text(status.money?.synced_at),
      estimate: est.sum,
      estimatePosts: est.reached,
      estimateLeftOut: est.leftOut,
      estimateNoMin: est.noMin,
      estimateWaiting: est.waiting
    },
    payouts: {
      claimable: num(status.payouts?.claimable_usd),
      sites: Array.isArray(status.payouts?.sites) ? (status.payouts!.sites as PayoutRow[]).filter(isObj) : []
    },
    views: {
      total: num(e.tracked) === 0 ? null : num(e.views),
      withWarmups: num(e.views_with_warmups),
      read: num(e.tracked),
      posts: num(e.posts),
      at: text(e.last_tracked),
      old: viewsAge === null || viewsAge > VIEWS_OLD_AFTER_MIN
    },
    clips: { ready: readyClips(status), held: num(status.clips?.unpostable) },
    timesSent: (status.post_plan ?? []).some((p) => p.next_slot_at !== undefined),
    planned: (status.post_plan ?? []).some((p) => text(p.account) !== null && saysNext(p)),
    lanes: lanes(status),
    needs: needs(status, stale, phase, now),
    problems: problemsOf(status.errors).know,
    resting: resting(status),
    needsKnown:
      Array.isArray(raw.blocks) &&
      raw.blocks.every(isObj) &&
      Array.isArray(raw.muted) &&
      raw.muted.every(isObj) &&
      (raw.needs_you === null ? false : Array.isArray(raw.needs_you) ? raw.needs_you.every(isObj) : true)
  }
}

/** OP14: length of a view bar, 0 to 1, on the scale of the most viewed post shown. */
export const meter = (views: number, top: number): number => (top > 0 ? Math.min(1, views / top) : 0)

/* ---------- words ---------- */

export const STATE_WORDS: Record<PostState | StoredState, string> = {
  ready: 'Ready to post',
  waiting: 'Waiting for its slot',
  held: 'Held back',
  blocked: 'Will not be posted',
  made: 'Not posted',
  pending: 'Pending',
  approved: 'Approved',
  paid: 'Paid',
  rejected: 'Rejected',
  not_submitted: 'Not submitted',
  warmup: 'Warm-up',
  unpaid: 'Not paid, grows the channel',
  no_campaign: 'No campaign',
  posting: 'Being posted',
  unconfirmed: 'Not confirmed',
  lost: 'Not found online',
  failed: 'Posting failed',
  unknown: 'Unknown'
}

const whole = new Intl.NumberFormat('en-US')
const cents = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' })
const exact = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 20 })

/** OP2 */
export const fmtCount = (v: number | null | undefined) => {
  const n = num(v)
  return n === null ? 'Unknown' : whole.format(n)
}
/** OP2: singular for 1, plural otherwise ("1 post", "2 posts"). */
export const plural = (v: number, one: string, many = `${one}s`) => `${fmtCount(v)} ${v === 1 ? one : many}`
export const fmtUsd = (v: number | null | undefined) => {
  const n = num(v)
  return n === null ? 'Unknown' : cents.format(n)
}
/** OP26: a pay rate as it is, never rounded, with at least two decimals */
export const fmtRate = (v: number | null | undefined) => {
  const n = num(v)
  return n === null ? 'Unknown' : exact.format(n)
}
/** OP25: an estimate too small for a cent is not nothing */
export const fmtGuess = (v: number | null | undefined) => {
  const n = num(v)
  return n === null ? 'Unknown' : n > 0 && cents.format(n) === '$0.00' ? 'under $0.01' : `~${cents.format(n)}`
}

export function fmtAge(iso: string | null | undefined, now: number): string {
  const m = ageMinutes(iso, now)
  if (m === null) return 'unknown time'
  if (m < 1) return 'just now'
  if (m < 60) return `${Math.floor(m)} min ago`
  if (m < 48 * 60) return `${Math.floor(m / 60)} h ago`
  return `${plural(Math.floor(m / 1440), 'day')} ago`
}

const clock = (d: Date) => d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })

/** A time in the reader's own zone: "today 18:30", "tomorrow 09:10", "Mon 5 Jan 09:10". */
export function fmtDay(iso: string | null | undefined, now = Date.now()): string {
  const t = iso ? Date.parse(iso) : NaN
  if (!Number.isFinite(t)) return 'at an unknown time'
  const d = new Date(t)
  const midnight = new Date(now).setHours(0, 0, 0, 0)
  const days = Math.round((new Date(t).setHours(0, 0, 0, 0) - midnight) / 86_400_000)
  if (days === 0) return `today ${clock(d)}`
  if (days === 1) return `tomorrow ${clock(d)}`
  return `${d.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' })} ${clock(d)}`
}

export function clipDate(iso: string | null): string | null {
  if (!iso || !Number.isFinite(Date.parse(iso))) return null
  return new Date(iso).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' })
}

/** CL7: a clip without a title and a campaign is named by its account and time. */
export function clipName(p: Pick<Post, 'title' | 'campaign' | 'platform' | 'postedAt' | 'triedAt'>, account: string, now: number): string {
  const known = p.title ?? p.campaign
  if (known) return known
  const at = whenOf(p)
  const when = Number.isFinite(Date.parse(at ?? '')) ? fmtDay(at, now) : null
  return [account || 'New clip', when].filter(Boolean).join(', ')
}

/** OP10: when the next slot is. A slot in the past is due now. */
export function fmtSlot(iso: string | null, now: number): string {
  const t = iso ? Date.parse(iso) : NaN
  if (!Number.isFinite(t)) return 'Time unknown'
  if (t <= now) return 'Due now'
  const s = fmtDay(iso, now)
  return s[0].toUpperCase() + s.slice(1)
}
