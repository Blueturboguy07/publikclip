// Campaigns: what pays, from when, how much is left and why the bot leaves one out. Rules CA1 to CA13 in docs/INVARIANTS.md.
import type { MarketplaceCampaign } from '../types'
import { postKey } from './clips'
import { allPosts, clean, fmtCount, httpsOnly, lookup, num, plural, text } from './model'
import type { Post } from './model'
import type { RawCampaign, RawStatus } from './types'

export type Standing = 'works' | 'joined' | 'skipped' | 'open' | 'closed'

export interface Rate {
  platform: string
  usd: number | null
  need: number | null
  needExact: boolean
}

/** what one more clip would bring on one of our accounts */
export interface OnAccount {
  account: string
  platform: string
  need: number | null
  /** the page was not read, so the bot counts with a usual minimum */
  needAssumed: boolean
  usd: number | null
  usual: number | null
  settled: number | null
  ready: number | null
  byHand: number
  blocked: string[]
  /** CA13 */
  codes: string[]
  reason: string | null
}

export interface CampaignRow {
  id: string
  title: string
  source: string
  /** the marketplace's own id, to find the same campaign in the app (CA1) */
  marketId: string | null
  standing: Standing
  joined: boolean | null
  /** newest post of ours for it, when a post of it is known */
  lastPost: string | null
  accounts: OnAccount[]
  /** why no pay is expected; null when some is, or when it is not known */
  noPay: string | null
  /** most we expect of one clip */
  expected: number | null
  /** why the bot leaves it out, each in plain words */
  why: string[]
  /** codes without plain words, as the bot wrote them (CA13) */
  codes: string[]
  /** highest paying platform first */
  rates: Rate[]
  maxPayout: number | null
  budgetLeft: number | null
  budgetTotal: number | null
  /** when the bot read its own budget; null for one that the app filled in */
  budgetReadAt: string | null
  endsAt: string | null
  ready: number | null
  posted: number | null
  /** checks our clips did not pass, most frequent first */
  failed: { what: string; n: number }[]
  warn: string[]
  rules: string | null
  ruleLinks: { url: string; read: boolean }[]
  url: string | null
  /** the same campaign in this app's own list: footage, submit, tags */
  app: MarketplaceCampaign | null
}

export const SOURCE_WORDS: Record<string, string> = {
  contentrewards: 'Content Rewards',
  clipster: 'Clipster',
  vyro: 'Vyro'
}
/** CA3: platforms with the same figure together, in the order of the rates */
export function byFigure(rates: Rate[], words: (r: Rate) => string): { figure: string; platforms: string[] }[] {
  const groups = new Map<string, string[]>()
  for (const r of rates) groups.set(words(r), [...(groups.get(words(r)) ?? []), r.platform])
  return [...groups].map(([figure, platforms]) => ({ figure, platforms }))
}

/** CA14: how many live campaigns the bot knows and how many it sent, when it sent fewer. `exact` false: at least so many. */
export function cutOff(raw: RawStatus | null): { sent: number; live: number; exact: boolean } | null {
  const list = raw && clean(raw).campaigns
  const live = Object.values(raw?.sources ?? {}).map((s) => num(s?.live))
  const sum = live.reduce<number>((n, k) => n + (k ?? 0), 0)
  return list && sum > list.length ? { sent: list.length, live: sum, exact: !live.includes(null) } : null
}

export const sourceName = (s: string) => SOURCE_WORDS[s] ?? (s || 'Unknown')

/** CA5: what a campaign asks for that the bot does not do */
const ASKS: Record<string, string> = {
  required_sound: 'Wants a set sound on the clip',
  music_campaign: 'Music campaign, only its own sound counts',
  dedicated_account: 'Wants an account made only for it',
  required_overlay: 'Wants its own logo or text on the video',
  caption_text: 'Wants fixed wording under the post',
  ai_generated: 'Wants videos made by AI',
  audience_requirement: 'Wants a certain audience, clips may be rejected',
  account_minimum: 'Wants bigger or older accounts than ours',
  manual_only: 'Does not allow automatic clipping',
  creator_footage: 'Wants your own face or voice in the clip',
  pinned_comment: 'Wants a pinned comment under each post',
  paid_label: 'Wants the paid partnership label switched on',
  bio_setup: 'Wants a link in the account bio',
  analytics_proof: 'Wants a screenshot of the statistics with each clip',
  brand_end_card: 'Wants the brand named at the end of the video',
  disclosure: 'Wants a paid notice, the rules do not say which',
  disclosure_in_video: 'Wants a paid notice inside the video',
  no_rules: 'Its rules could not be found'
}

/** CA12: why the bot does not take a campaign at all, by the start of its code */
const GATES: Record<string, string> = {
  campaign_not_active: 'It is not open',
  requires_application_not_accepted: 'Wants an application first',
  gambling_or_adult: 'Gambling or adult content',
  not_clipping: 'Not a clipping campaign',
  geo_or_language_targeted: 'Wants a certain country or language',
  brief_forbids_required_edits: 'Its rules forbid the way we edit',
  campaign_ended: 'It has ended',
  no_account_on_campaign_platforms: 'We have no account on its platforms',
  cannot_cash_out_by_deadline: 'It ends too soon to be paid',
  rate_suspect: 'Its pay rate looks wrong',
  no_payout_rate: 'It names no pay rate'
}

const CHECKS: Record<string, string> = {
  dead_air_first_2s: 'Silence in the first 2 seconds',
  choppy_opening: 'Jumpy start',
  wordless_opening: 'Nobody speaks at the start',
  start_guard_too_short: 'Start too short',
  originality_gate: 'Too close to the original video',
  under_min_length: 'Shorter than the campaign allows',
  too_short: 'Too short',
  sponsor_read: 'Contains an advert'
}

/** no underscores in a sentence; an address keeps them, else it leads nowhere */
const spaced = (s: string) =>
  s
    .split(/(https?:\/\/\S+)/)
    .map((part, i) => (i % 2 ? part : part.replace(/_+/g, ' ')))
    .join('')
    .trim()

/** CA6: the name of a failed check; an unknown one keeps its code without the underscores */
const checkName = (code: string) => {
  const plain = lookup(CHECKS, code) ?? spaced(code)
  return plain[0] ? plain[0].toUpperCase() + plain.slice(1) : plain
}

const CODE = /^\w+(:\w+)*$/
/** a code of the bot's campaign checks; what follows the colon can be anything */
const GATE = /^[a-z0-9]+(_[a-z0-9]+)+(:.*)?$/i
const parts = (list: string) => list.split(/[,;]/).map((c) => c.trim()).filter(Boolean)

/** CA5: at least one reason for a text that blocks, and no reason that is empty. */
export function whyBlocked(blocked: unknown): string[] {
  return whyOf(reasonsOf(blocked))
}

/** a reason in words, or a code the app has no words for */
type Reason = string | { code: string }

const NO_REASON = 'Reason unknown'
const reasonsOf = (blocked: unknown): Reason[] => {
  const b = text(blocked)
  if (!b) return []
  const all = reasonsIn(b)
  return all.length > 0 ? all : [{ code: b }]
}
/** CA13: words only; a campaign with nothing but unknown codes says so */
const whyOf = (all: Reason[]): string[] => {
  const why = unique(all.flatMap((r) => (typeof r === 'string' ? [spaced(r)] : [])).filter(Boolean))
  return why.length > 0 || all.length === 0 ? why : [NO_REASON]
}
const codesOf = (all: Reason[]) => all.flatMap((r) => (typeof r === 'string' ? [] : [r.code]))

const fromCode = (c: string): Reason => {
  const head = c.split(':')[0]
  return lookup(ASKS, c) ?? lookup(GATES, head) ?? (head.startsWith('budget_spent_over_') ? 'Its budget is almost used up' : /\s/.test(c) && !GATE.test(c) ? c : { code: c })
}

/** CA12: the word "paused" alone names no reason */
const pausedReasons = (paused: unknown) => (/^paused$/i.test(text(paused) ?? '') ? [] : reasonsOf(paused))

function reasonsIn(b: string): Reason[] {
  const asks = /^requirements?: ([^(]+)/.exec(b)
  if (asks) return parts(asks[1]).map(fromCode)
  const gates = b.split(/,\s+/)
  if (gates.every((c) => GATE.test(c))) return gates.map(fromCode)
  const codes = parts(b)
  if (codes.length > 1 && codes.every((c) => CODE.test(c))) return codes.flatMap(reasonsIn)
  const no = /^not allowed: ([^;]+)/.exec(b)
  if (no) return [no[1].trim()]
  if (b === 'member rules not read') return ['Its rules for members have not been read yet']
  if (b === 'rule sheet not read') return ['Its rules have not been read yet']
  if (b.startsWith('rules link not read')) return ['A linked page with its rules has not been read yet']
  if (b === 'required sound') return [ASKS.required_sound]
  if (b === 'campaign page not read') return ['Its page has not been read yet']
  if (b === 'needs draft approval') return ['The brand must approve each clip first']
  if (b === 'the campaign scores 0') return ['The bot rates it as not worth it']
  if (b.startsWith('pays $0.00 per 1,000 views on Instagram')) return ['Pays nothing on Instagram']
  if (b.startsWith('owner only: ')) return ['Has terms only you can accept']
  const site = /^site demands (.+)$/.exec(b)
  if (site) return parts(site[1]).map((c) => `Its page asks for: ${c}`)
  const page = /^page status: ([^;]*)/.exec(b)
  if (page) return [/budget|spent|full/i.test(b) ? 'Its budget is used up' : /paused/i.test(b) ? 'Paused by the brand' : 'Takes no clips at the moment']
  if (/^(budget (spent|full|used up)|out of budget)$/i.test(b)) return ['Its budget is used up']
  if (b === 'not accepting') return ['Takes no clips at the moment']
  if (/^paused\b/i.test(b)) return ['Paused by the brand']
  return codes.every((c) => CODE.test(c)) ? codes.map(fromCode) : [b]
}

/** CA6: "dead_air_first_2s 7, too_short 1" */
export function failedChecks(rejects: unknown): CampaignRow['failed'] {
  return (text(rejects) ?? '')
    .split(',')
    .flatMap((part) => {
      const m = /^\s*(\S+) (\d+)\s*$/.exec(part)
      return m ? [{ what: checkName(m[1]), n: Number(m[2]) }] : []
    })
    .sort((a, b) => b.n - a.n)
}

/** CA2: total minus spent, only when both are known; never below 0. */
export function budgetLeft(total: unknown, spent: unknown): number | null {
  const t = num(total)
  const s = num(spent)
  return t === null || s === null ? null : Math.max(0, t - s)
}

/** at the same rate, the platform whose needed views are known comes first */
const byRate = (a: Rate, b: Rate) => (b.usd ?? -1) - (a.usd ?? -1) || Number(b.need !== null) - Number(a.need !== null)

/** CA3 */
function rateOf(platform: string, usd: number | null, need: number | null, stated: number | null): Rate {
  return { platform, usd, need: need || stated || null, needExact: Boolean(need) }
}

/** CA4: posts older than this do not show that the bot still works on it */
export const RECENT_DAYS = 3

/** CA4. `may` is true when the bot is known to be allowed to post for it now, null when that is not known. */
function standingOf(status: string | null, closed: boolean, blocked: boolean, may: boolean | null, active: boolean): Standing {
  if (closed || (status && /^(closed|ended|expired|full|done)$/.test(status))) return 'closed'
  if (blocked || status === 'paused') return 'skipped'
  if (status !== 'joined') return 'open'
  return may === true && active ? 'works' : 'joined'
}

/** two leading digits: 24,731 is "about 25,000" */
const about = (v: number) => {
  const step = 10 ** Math.max(0, Math.floor(Math.log10(Math.max(1, v))) - 1)
  return Math.round(v / step) * step
}

/** CA10: why one clip is expected to bring nothing on this account. */
function whyNoPay(a: OnAccount): string {
  const r = a.reason ?? ''
  if (r.startsWith('It pays nothing per view')) return 'Pays nothing per view there'
  if (r.startsWith('The budget left')) return 'The budget left is smaller than its smallest payout'
  if (a.need && (a.usual === null || a.usual < a.need)) {
    const need = about(a.need)
    const tail = a.usual === null ? 'ours are not known yet' : null
    const guess = a.needAssumed ? 'Probably needs' : 'Needs'
    if (tail) return `${guess} about ${plural(need, 'view')}, ${tail}`
    const usual = about(a.usual!)
    return usual < need
      ? `${guess} about ${plural(need, 'view')}, we usually get ${usual === 0 ? 'almost none' : `about ${fmtCount(usual)}`}`
      : `${guess} ${plural(a.need, 'view')}, we usually get ${fmtCount(a.usual)}`
  }
  return r.split('. ')[0].replace(/\.$/, '') || 'Reason unknown'
}

/** CA9: the rows of `expected` that belong to this campaign, by id, else by a title that is there once. */
function onAccounts(c: RawCampaign, status: RawStatus): OnAccount[] {
  const id = text(c.id)
  const once = (status.campaigns ?? []).filter((x) => x.title === c.title).length === 1
  const known = id !== null && !id.startsWith('<')
  return (status.expected ?? []).flatMap((a) =>
    (a.campaigns ?? [])
      .filter((x) => (known && x.campaign ? x.campaign === id : once && x.title === c.title))
      .map((x) => ({
        codes: codesOf(reasonsOf(x.blocked)),
        account: text(a.account) ?? '',
        platform: text(a.platform)?.toLowerCase() ?? '',
        need: num(x.need),
        needAssumed: x.need_assumed === true,
        usd: num(x.expected_usd),
        usual: num(a.median_views),
        settled: num(a.settled_posts),
        ready: num(x.ready),
        byHand: x.by_hand?.length ?? 0,
        blocked: whyBlocked(x.blocked),
        reason: text(x.reason)
      }))
  )
}

/** share of the needed views we usually get; decides which account speaks for the campaign */
const reach = (a: OnAccount) => (a.usual ?? 0) / Math.max(1, a.need ?? 1)

const unique = (xs: string[]) => [...new Set(xs)]

function fromBot(c: RawCampaign, i: number, bot: RawStatus, posts: Post[], now: number): CampaignRow {
  const accounts = onAccounts(c, bot)
  const free = accounts.filter((a) => a.blocked.length === 0)
  const sent = Array.isArray(bot.expected)
  const status = text(c.status)?.toLowerCase() ?? null
  const gated = status === 'gated'
  const blocked = gated || c.paused === true || (accounts.length > 0 ? free.length === 0 : whyBlocked(c.blocked).length > 0)
  const reasons = blocked ? [...(c.paused === true ? pausedReasons(c.paused_why) : []), ...(gated ? reasonsOf(c.gated_why) : []), ...reasonsOf(c.blocked)] : []
  const said = blocked ? unique([...whyOf(reasons), ...accounts.flatMap((a) => a.blocked)]) : []
  const why = said.length > 1 ? said.filter((w) => w !== NO_REASON) : said
  const failed = failedChecks(c.rejects)
  const known = new Set(Object.values(CHECKS))
  const odd = (text(c.rejects) ?? '').split(',').map((r) => r.trim()).filter((r) => /^\S+ \d+$/.test(r) && !lookup(CHECKS, r.split(' ')[0]))
  const warnings = (text(c.warnings) ?? '').split(',').flatMap((w) => (w.trim() ? [fromCode(w.trim())] : []))
  const left = budgetLeft(c.budget_total, c.budget_spent)
  // CA12: an older bot says that it holds the clips, not why
  if (c.paused === true && why.length === 0) why.push(left === 0 ? 'Its budget is used up' : 'Paused or out of budget')
  if (gated && why.length === 0) why.push('Does not pass the checks of the bot')
  const footage = text(c.footage)
  const platforms = [...new Set([...(c.platforms ?? []), ...Object.keys(c.cpm ?? {})])]
  if (status === 'paused' && why.length === 0) why.push('Paused by the brand')
  // every joined campaign that fits an account is in `expected`, as long as the list was not cut
  if (sent && accounts.length === 0 && status === 'joined' && why.length === 0 && !bot.expected!.some((a) => num(a.more))) why.push('Fits none of our accounts')

  const key = text(c.key)
  const once = (bot.campaigns ?? []).filter((x) => x.title === c.title).length === 1
  const own = posts.filter((p) => (p.campaignKey && key ? p.campaignKey === key : once && p.campaign !== null && p.campaign === text(c.title))).filter((p) => p.state !== 'failed')
  const times = own.flatMap((p) => (Number.isFinite(Date.parse(p.postedAt ?? '')) ? [Date.parse(p.postedAt!)] : []))
  const last = times.length ? Math.max(...times) : null
  const recent = last !== null && now - last <= RECENT_DAYS * 86_400_000
  const ready = accounts.length > 0 ? free.some((a) => (a.ready ?? 0) > 0) : (num(c.ready) ?? 0) > 0
  const speaker = [...(free.length ? free : accounts)].sort((a, b) => reach(b) - reach(a))[0]
  // CA4: without `expected`, the bot's own word that it does not hold the campaign is enough
  const may = free.length > 0 ? true : sent ? false : c.paused === false && c.closed === false ? true : null
  const pays = accounts.map((a) => a.usd)
  const zero = pays.length > 0 && pays.every((v) => v === 0)
  const id = text(c.id)
  return {
    id: key ?? (id && !id.startsWith('<') ? id : `bot:${i}`),
    title: text(c.title) ?? 'Name unknown',
    source: text(c.source) ?? '',
    marketId: text(c.market_id),
    standing: standingOf(status, c.closed === true && !gated, blocked, may, ready || (recent && !footage)),
    joined: status === null ? null : status === 'joined',
    lastPost: last === null ? null : new Date(last).toISOString(),
    accounts,
    noPay: zero ? whyNoPay(speaker) : null,
    expected: pays.some((v) => v !== null) ? Math.max(...pays.map((v) => v ?? 0)) : null,
    why: footage ? [...why, footage === 'footage file over the size limit' ? 'Its footage file is too big' : 'Its footage is used up, it needs a new link'] : why,
    codes: unique([...codesOf([...reasons, ...warnings]), ...accounts.flatMap((a) => a.codes), ...odd]),
    rates: platforms.map((p) => rateOf(p, num(c.cpm?.[p]), num(c.need?.[p]) || (accounts.find((a) => a.platform === p && !a.needAssumed)?.need ?? null), num(c.min_views))).sort(byRate),
    maxPayout: num(c.max_payout),
    budgetLeft: left,
    budgetReadAt: left === null ? null : text(c.budget_read_at),
    budgetTotal: num(c.budget_total),
    endsAt: text(c.ends_at),
    ready: num(c.ready),
    posted: num(c.posted),
    failed: failed.filter((f) => known.has(f.what)),
    warn: warnings.flatMap((w) => (typeof w === 'string' ? [w] : [])),
    rules: text(c.requirements),
    ruleLinks: (c.rule_links ?? []).flatMap((l) => (httpsOnly(l.url) ? [{ url: l.url!, read: l.status === 'ok' }] : [])),
    url: httpsOnly(c.url),
    app: null
  }
}

/** CA1: the app puts "clipster-" or "vyro-" before the marketplace's id, as the bot does */
const ownId = (c: MarketplaceCampaign) =>
  text(/^(clipster|vyro)$/.test(c.source) && c.id.startsWith(`${c.source}-`) ? c.id.slice(c.source.length + 1) : c.id)

function fromApp(c: MarketplaceCampaign): CampaignRow {
  const reasons = c.gated ? (c.gate_reasons ?? []).flatMap(reasonsOf) : []
  const why = whyOf(reasons)
  const status = c.status?.toLowerCase() || null
  return {
    id: c.id,
    title: c.title,
    source: c.source,
    marketId: ownId(c),
    standing: standingOf(status, false, why.length > 0, null, false),
    joined: status === null ? null : status === 'joined',
    lastPost: null,
    accounts: [],
    noPay: null,
    expected: null,
    why,
    codes: unique(codesOf(reasons)),
    rates: c.platforms.map((p) => rateOf(p, num(c.us_rates_by_platform?.[p] ?? c.cpm_by_platform?.[p]), null, num(c.min_views))).sort(byRate),
    maxPayout: num(c.max_payout_per_clip),
    budgetLeft: num(c.budget_remaining) ?? budgetLeft(c.budget_total, c.budget_spent),
    budgetReadAt: null,
    budgetTotal: num(c.budget_total),
    endsAt: text(c.ends_at),
    ready: num(c.ready_clips_count),
    posted: null,
    failed: [],
    warn: [],
    rules: text(c.brief_summary),
    ruleLinks: [],
    url: httpsOnly(c.url),
    app: c
  }
}

const sameName = (source: string, title: string) => `${source}|${title.toLowerCase().replace(/\s+/g, ' ').trim()}`

const ORDER: Standing[] = ['works', 'joined', 'skipped', 'open', 'closed']

/** CA1: one row per campaign. The bot's words win; the app's list fills what the bot does not send. */
export function campaignRows(sent: RawStatus | null, app: MarketplaceCampaign[], now: number): CampaignRow[] {
  const status = sent && clean(sent)
  const posts = status ? allPosts(status) : []
  const bot = (status?.campaigns ?? []).map((c, i) => fromBot(c, i, status!, posts, now))
  const count = (keys: string[]) => {
    const n = new Map<string, number>()
    for (const k of keys) n.set(k, (n.get(k) ?? 0) + 1)
    return n
  }
  // a title that is there twice joins nothing: it would be a guess which one is meant
  const botNames = count(bot.map((r) => sameName(r.source, r.title)))
  const appNames = count(app.map((c) => sameName(c.source, c.title)))
  const idOf = (source: string, id: string | null) => (id ? `${source}|${id}` : '')
  const botIds = count(bot.map((r) => idOf(r.source, r.marketId)))
  const appIds = count(app.map((c) => idOf(c.source, ownId(c))))
  const botUrls = count(bot.map((r) => postKey(r.url) ?? ''))
  const appUrls = count(app.map((c) => postKey(c.url) ?? ''))
  const rest: CampaignRow[] = []
  for (const c of app) {
    const name = sameName(c.source, c.title)
    const page = postKey(c.url)
    const own = fromApp(c)
    const market = idOf(c.source, own.marketId)
    const row =
      bot.find((r) => r.id === c.id) ??
      (market && botIds.get(market) === 1 && appIds.get(market) === 1 ? bot.find((r) => idOf(r.source, r.marketId) === market) : undefined) ??
      (page && botUrls.get(page) === 1 && appUrls.get(page) === 1 ? bot.find((r) => postKey(r.url) === page) : undefined) ??
      (botNames.get(name) === 1 && appNames.get(name) === 1 ? bot.find((r) => sameName(r.source, r.title) === name) : undefined)
    if (!row) {
      rest.push(own)
      continue
    }
    row.app = c
    row.budgetLeft ??= own.budgetLeft
    row.budgetTotal ??= own.budgetTotal
    row.maxPayout ??= own.maxPayout
    row.endsAt ??= own.endsAt
    row.url ??= own.url
    row.rules ??= own.rules
  }
  // CA8
  return [...bot, ...rest].sort(
    (a, b) =>
      ORDER.indexOf(a.standing) - ORDER.indexOf(b.standing) ||
      (b.ready ?? 0) - (a.ready ?? 0) ||
      (b.posted ?? 0) - (a.posted ?? 0) ||
      (b.rates[0]?.usd ?? 0) - (a.rates[0]?.usd ?? 0) ||
      a.title.localeCompare(b.title)
  )
}
