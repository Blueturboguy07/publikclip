// Campaigns: what pays, from when, how much is left and why the bot leaves one out. Rules CA1 to CA13 in docs/INVARIANTS.md.
import type { CampaignBriefAnswer, CampaignBriefItem, MarketplaceCampaign, ProfitGetAnswer, ProfitRankingItem, ProfitState } from '../types'
import { isPastedSource } from './pastedCampaign'
import { postKey } from './clips'
import { allPosts, clean, fmtCount, httpsOnly, lookup, num, plural, text } from './model'
import type { Post } from './model'
import type { RawCampaign, RawChecklistRow, RawStatus } from './types'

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

/** CA15: what the profit engine of the bot says about the next clip */
export interface Worth {
  rank: number
  state: 'keep' | 'test' | 'wait' | 'drop'
  usd: number
  /** of 100 clips, how many are paid */
  paid: number | null
  measured?: number | null
  need?: number | null
  reason: string
}

export interface CampaignRow {
  id: string
  /** campaign id expected by bot verbs such as source-add and campaign-brief */
  botId: string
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
  /** CA15; null when the bot has no fresh number for it */
  worth: Worth | null
  /** why the bot leaves it out, each in plain words */
  why: string[]
  /** true when blocked by unfair campaign rules and user can press Work anyway */
  unfairRules: boolean
  /** marketplace key when blocked because new clips for that marketplace are off */
  marketplaceOff: string | null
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
  /** user-added footage links surfaced by status.json when present */
  userSources: string[]
  /** Clipster brief buckets derived from status.json requirement_checklist (for remote read-only fallback) */
  checklistBrief: CampaignBriefAnswer | null
  /** the same campaign in this app's own list: footage, submit, tags */
  app: MarketplaceCampaign | null
}

export const SOURCE_WORDS: Record<string, string> = {
  clipster: 'Clipster',
  vyro: 'Vyro',
  clipping: 'CLIPPING',
  'clipping.net': 'CLIPPING',
  tryshoot: 'Try Shoot',
  shoot: 'Try Shoot',
  promotefun: 'Promote.fun',
  promote: 'Promote.fun',
  contentrewards: 'Content Rewards'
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

const UNFAIR_RULES: Record<string, string> = {
  engagement_minimum: 'Refuses clips under a set like rate',
  low_engagement_ban: 'Refuses accounts with low engagement',
  audience_demand: 'Refuses clips if too few viewers are from certain countries'
}

/** UX98, UX99: the bot can write several reasons into one text; these two are found wherever they stand */
const UNFAIR_CLAUSE = /(?:^|[,;])\s*unfair rules:\s*([^;]+?)\s*(?=[,;]\s*marketplace off:|;|$)/i
const MARKET_CLAUSE = /(?:^|[,;])\s*marketplace off:\s*([^\s,;]+)/i

const isUnfairBlocked = (raw: unknown): boolean => {
  const b = text(raw)
  if (!b) return false
  if (UNFAIR_CLAUSE.test(b)) return true
  return parts(b).some((c) => Boolean(lookup(UNFAIR_RULES, c)))
}

const marketplaceOffOf = (raw: unknown): string | null => {
  const b = text(raw)
  if (!b) return null
  const m = MARKET_CLAUSE.exec(b)
  return m ? m[1].toLowerCase() : null
}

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
  return (
    lookup(UNFAIR_RULES, c) ??
    lookup(ASKS, c) ??
    lookup(GATES, head) ??
    (head.startsWith('budget_spent_over_') ? 'Its budget is almost used up' : /\s/.test(c) && !GATE.test(c) ? c : { code: c })
  )
}

/** CA12: the word "paused" alone names no reason */
const pausedReasons = (paused: unknown) => (/^paused$/i.test(text(paused) ?? '') ? [] : reasonsOf(paused))

function reasonsIn(b: string): Reason[] {
  for (const [clause, say] of [
    [MARKET_CLAUSE, (name: string) => [`New clips for ${sourceName(name.toLowerCase())} are off`]],
    [UNFAIR_CLAUSE, (codes: string) => parts(codes).map((c) => lookup(UNFAIR_RULES, c) ?? fromCode(c))]
  ] as [RegExp, (found: string) => Reason[]][]) {
    const found = clause.exec(b)
    if (!found) continue
    const rest = [b.slice(0, found.index), b.slice(found.index + found[0].length)]
      .map((t) => t.replace(/^[\s,;]+|[\s,;]+$/g, ''))
      .filter(Boolean)
    return [...say(found[1]), ...rest.flatMap(reasonsOf)]
  }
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

const UNREAD_BRIEF = /(brief|rules?|footage)\b.*\b(could not be read|not (been )?read( yet)?)\b|\bcould not read (the )?(rules|brief|footage)\b/i

/** UX53: a campaign the user joins themself, held only by a brief not read yet, is open and not skipped. */
function onlyUnread(source: string, status: string | null, blocks: unknown[]): boolean {
  const said = blocks.flat().flatMap((b) => (typeof b === 'string' && b.trim() ? b.split(/;\s+/).filter((p) => p.trim()) : []))
  return isManualJoinSource(source) && status === 'open' && said.length > 0 && said.every((b) => UNREAD_BRIEF.test(b))
}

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

/** CA15: only a whole answer counts */
function worthOf(p: RawCampaign['profit']): Worth | null {
  const rank = num(p?.rank)
  const usd = num(p?.usd_per_clip)
  const state = (['keep', 'test', 'wait', 'drop'] as const).find((s) => s === p?.state)
  const reason = text(p?.reason)
  const paid = num(p?.p_paid)
  const measured = num(p?.measured) ?? num(p?.made)
  const need = num(p?.need)
  if (rank === null || usd === null || !state || !reason) return null
  return {
    rank,
    usd,
    state,
    reason,
    paid: paid === null || paid < 0 || paid > 1 ? null : Math.round(paid * 100),
    ...(measured !== null ? { measured } : {}),
    ...(need !== null ? { need } : {})
  }
}

/** CA15: where the next clips go: joined campaigns the bot may work on, in the order of its profit engine. */
export const nextUp = (rows: CampaignRow[], n = 3, offMarketplaces?: ReadonlySet<string>): CampaignRow[] =>
  rows
    .filter(
      (r) =>
        r.worth !== null &&
        (r.worth.state === 'keep' || r.worth.state === 'test') &&
        (r.standing === 'works' || r.standing === 'joined') &&
        !r.unfairRules &&
        r.marketplaceOff === null &&
        !offMarketplaces?.has(r.source.toLowerCase())
    )
    .sort((a, b) => a.worth!.rank - b.worth!.rank)
    .slice(0, n)

const unique = (xs: string[]) => [...new Set(xs)]

function fromBot(c: RawCampaign, i: number, bot: RawStatus, posts: Post[], now: number): CampaignRow {
  const accounts = onAccounts(c, bot)
  const free = accounts.filter((a) => a.blocked.length === 0)
  const sent = Array.isArray(bot.expected)
  const status = text(c.status)?.toLowerCase() ?? null
  const gated = status === 'gated'
  const idRaw = text(c.id)
  const onceForRaw = (bot.campaigns ?? []).filter((x) => x.title === c.title).length === 1
  const knownForRaw = idRaw !== null && !idRaw.startsWith('<')
  const rawAccountBlocked = (bot.expected ?? []).flatMap((a) =>
    (a.campaigns ?? [])
      .filter((x) => (knownForRaw && x.campaign ? x.campaign === idRaw : onceForRaw && x.title === c.title))
      .map((x) => x.blocked)
  )
  const rawBlocks: unknown[] = [c.blocked, c.paused_why, c.gated_why, ...rawAccountBlocked]
  const marketplaceOff = rawBlocks.map(marketplaceOffOf).find((m): m is string => m !== null) ?? null
  const unfairRules = rawBlocks.some(isUnfairBlocked)
  const blocked =
    gated ||
    c.paused === true ||
    unfairRules ||
    marketplaceOff !== null ||
    (accounts.length > 0 ? free.length === 0 : whyBlocked(c.blocked).length > 0)
  const reasons = blocked ? [...(c.paused === true ? pausedReasons(c.paused_why) : []), ...(gated ? reasonsOf(c.gated_why) : []), ...reasonsOf(c.blocked)] : []
  const said = blocked ? unique([...whyOf(reasons), ...accounts.flatMap((a) => a.blocked)]) : []
  const why = said.length > 1 ? said.filter((w) => w !== NO_REASON) : said
  const failed = failedChecks(c.rejects)
  const known = new Set(Object.values(CHECKS))
  const odd = (text(c.rejects) ?? '').split(',').map((r) => r.trim()).filter((r) => /^\S+ \d+$/.test(r) && !lookup(CHECKS, r.split(' ')[0]))
  const warnings = (text(c.warnings) ?? '').split(',').flatMap((w) => (w.trim() ? [fromCode(w.trim())] : []))
  const left = isPastedSource(c.source ?? '') ? num(c.budget_left) : budgetLeft(c.budget_total, c.budget_spent)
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
  const unread = c.paused !== true && onlyUnread(text(c.source) ?? '', status, rawBlocks)
  const standing = standingOf(status, c.closed === true && !gated, blocked && !unread, may, ready || (recent && !footage))
  const rowId = key ?? (id && !id.startsWith('<') ? id : `bot:${i}`)
  const botId = id && !id.startsWith('<') ? id : rowId
  const sourceStr = text(c.source) ?? ''
  const userSources = collectUserSources(c, bot, botId, rowId)
  const checklistBrief =
    sourceStr.toLowerCase() === 'clipster' ? briefFromChecklist(botId, c.requirement_checklist, text(c.blocked)) : null
  return {
    id: rowId,
    botId,
    title: text(c.title) ?? 'Name unknown',
    source: sourceStr,
    marketId: text(c.market_id),
    standing,
    joined: status === null ? null : status === 'joined',
    lastPost: last === null ? null : new Date(last).toISOString(),
    accounts,
    noPay: zero ? whyNoPay(speaker) : null,
    expected: pays.some((v) => v !== null) ? Math.max(...pays.map((v) => v ?? 0)) : null,
    worth: worthOf(c.profit),
    why: footage ? [...why, footage === 'footage file over the size limit' ? 'Its footage file is too big' : 'Its footage is used up, it needs a new link'] : why,
    unfairRules,
    marketplaceOff,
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
    userSources,
    checklistBrief,
    app: null
  }
}

/** CA1: the app puts "clipster-" or "vyro-" before the marketplace's id, as the bot does */
const ownId = (c: MarketplaceCampaign) =>
  text(/^(clipster|vyro)$/.test(c.source) && c.id.startsWith(`${c.source}-`) ? c.id.slice(c.source.length + 1) : c.id)

function fromApp(c: MarketplaceCampaign): CampaignRow {
  const gateRaw = c.gated ? (c.gate_reasons ?? []) : []
  const reasons = gateRaw.flatMap(reasonsOf)
  const why = whyOf(reasons)
  const unfairRules = gateRaw.some(isUnfairBlocked)
  const marketplaceOff = gateRaw.map(marketplaceOffOf).find((m): m is string => m !== null) ?? null
  const status = c.status?.toLowerCase() || null
  const held = why.length > 0 || unfairRules || marketplaceOff !== null
  const standing = standingOf(status, false, held && !onlyUnread(c.source, status, gateRaw), null, false)
  return {
    id: c.id,
    botId: c.id,
    title: c.title,
    source: c.source,
    marketId: ownId(c),
    standing,
    joined: status === null ? null : status === 'joined',
    lastPost: null,
    accounts: [],
    noPay: null,
    expected: null,
    worth: null,
    why,
    unfairRules,
    marketplaceOff,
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
    userSources: [],
    checklistBrief: null,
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

export type CampaignSort = 'expected' | 'standing' | 'rate' | 'budget'

export const isManualJoinSource = (source: string) => source === 'clipster' || source === 'vyro'

export function profitStateLabel(worth: Pick<Worth, 'state' | 'measured' | 'need'>): string {
  if (worth.state === 'keep') return 'Keep'
  if (worth.state === 'test') {
    if (worth.measured != null && worth.need != null && worth.need > 0) {
      return `Testing ${worth.measured} of ${worth.need}`
    }
    return 'Testing'
  }
  if (worth.state === 'wait') return 'Waiting'
  return 'Dropped'
}

export function expectedPerClip(row: CampaignRow): number | null {
  if (row.worth && Number.isFinite(row.worth.usd)) return row.worth.usd
  if (row.expected !== null && Number.isFinite(row.expected)) return row.expected
  return null
}

const PROFIT_STATES: readonly ProfitState[] = ['keep', 'test', 'wait', 'drop']

export function mergeProfitPlan(rows: CampaignRow[], plan: ProfitGetAnswer | null): CampaignRow[] {
  if (!plan || !Array.isArray(plan.ranking) || plan.ranking.length === 0) return rows
  const byKey = new Map<string, { r: ProfitRankingItem; pos: number }>()
  const byTitle = new Map<string, { r: ProfitRankingItem; pos: number }>()
  const titleCounts = new Map<string, number>()
  for (const r of plan.ranking) {
    const k = (r.title ?? '').toLowerCase().trim()
    if (k) titleCounts.set(k, (titleCounts.get(k) ?? 0) + 1)
  }
  plan.ranking.forEach((r, i) => {
    const entry = { r, pos: i + 1 }
    if (r.key) byKey.set(r.key, entry)
    if (r.id) byKey.set(r.id, entry)
    const tk = (r.title ?? '').toLowerCase().trim()
    if (tk && titleCounts.get(tk) === 1) byTitle.set(tk, entry)
  })
  return rows.map((row) => {
    const hit =
      byKey.get(row.id) ??
      (row.marketId ? byKey.get(row.marketId) : undefined) ??
      byTitle.get(row.title.toLowerCase().trim())
    if (!hit) return row
    const { r, pos } = hit
    const validState = PROFIT_STATES.find((s) => s === r.state) ?? null
    const usdVal = num(r.usd_per_clip)
    const rankVal = num(r.rank)
    const measuredVal = num(r.measured)
    const neededVal = num(r.needed)
    const reasonVal = text(r.reason) ?? row.worth?.reason ?? ''
    if (validState === null && usdVal === null) {
      return row
    }
    const finalUsd = usdVal ?? row.worth?.usd ?? null
    const nextExpected = usdVal ?? row.expected
    if (finalUsd === null) {
      return { ...row, expected: nextExpected }
    }
    return {
      ...row,
      expected: nextExpected,
      worth: {
        rank: rankVal ?? row.worth?.rank ?? pos,
        state: validState ?? row.worth?.state ?? 'wait',
        usd: finalUsd,
        paid: row.worth?.paid ?? null,
        measured: measuredVal ?? row.worth?.measured ?? null,
        need: neededVal ?? row.worth?.need ?? null,
        reason: reasonVal
      }
    }
  })
}

export function sortCampaignRows(rows: CampaignRow[], sort: CampaignSort): CampaignRow[] {
  const list = [...rows]
  if (sort === 'standing') {
    return list.sort(
      (a, b) =>
        ORDER.indexOf(a.standing) - ORDER.indexOf(b.standing) ||
        (b.ready ?? 0) - (a.ready ?? 0) ||
        (b.posted ?? 0) - (a.posted ?? 0) ||
        (b.rates[0]?.usd ?? 0) - (a.rates[0]?.usd ?? 0) ||
        a.title.localeCompare(b.title)
    )
  }
  if (sort === 'rate') {
    return list.sort(
      (a, b) =>
        Number(a.standing === 'closed') - Number(b.standing === 'closed') ||
        (b.rates[0]?.usd ?? -1) - (a.rates[0]?.usd ?? -1) ||
        a.title.localeCompare(b.title)
    )
  }
  if (sort === 'budget') {
    return list.sort(
      (a, b) =>
        Number(a.standing === 'closed') - Number(b.standing === 'closed') ||
        (b.budgetLeft ?? -1) - (a.budgetLeft ?? -1) ||
        a.title.localeCompare(b.title)
    )
  }
  // UX50: default sort by expected money per clip (non-closed first, known expected money first).
  return list.sort((a, b) => {
    const aClosed = a.standing === 'closed' ? 1 : 0
    const bClosed = b.standing === 'closed' ? 1 : 0
    if (aClosed !== bClosed) return aClosed - bClosed
    const ae = expectedPerClip(a)
    const be = expectedPerClip(b)
    if (ae !== null && be !== null && be !== ae) return be - ae
    if ((ae !== null) !== (be !== null)) return ae !== null ? -1 : 1
    const ar = a.worth?.rank ?? Number.MAX_SAFE_INTEGER
    const br = b.worth?.rank ?? Number.MAX_SAFE_INTEGER
    if (ar !== br) return ar - br
    return (
      ORDER.indexOf(a.standing) - ORDER.indexOf(b.standing) ||
      (b.rates[0]?.usd ?? -1) - (a.rates[0]?.usd ?? -1) ||
      a.title.localeCompare(b.title)
    )
  })
}

export interface BestJoinCandidate {
  id: string
  title: string
  source: string
  url: string | null
  usdPerClip: number | null
  reason: string
  rowId: string | null
}

export function bestOpenCampaign(
  rows: CampaignRow[],
  plan: ProfitGetAnswer | null,
  offMarketplaces?: ReadonlySet<string>
): BestJoinCandidate | null {
  const ranking = Array.isArray(plan?.ranking) ? plan.ranking : []
  const openRanked = ranking
    .map((item, idx) => {
      const match =
        rows.find(
          (r) =>
            r.id === item.key ||
            r.id === item.id ||
            (r.marketId !== null && (r.marketId === item.id || r.marketId === item.key)) ||
            r.title.toLowerCase().trim() === (item.title ?? '').toLowerCase().trim()
        ) ?? null
      return { item, idx, match }
    })
    .filter(({ item, match }) => {
      if (item.joined) return false
      if (text(item.blocked)) return false
      const itemSource = (match?.source ?? item.source ?? '').toLowerCase()
      if (itemSource && offMarketplaces?.has(itemSource)) return false
      if (
        match &&
        (match.standing === 'closed' ||
          match.standing === 'skipped' ||
          match.standing === 'joined' ||
          match.standing === 'works' ||
          match.unfairRules ||
          match.marketplaceOff !== null ||
          match.why.length > 0)
      ) {
        return false
      }
      return Boolean(item.title)
    })
    .sort((a, b) => {
      const au = num(a.item.usd_per_clip) ?? (a.match ? expectedPerClip(a.match) : null)
      const bu = num(b.item.usd_per_clip) ?? (b.match ? expectedPerClip(b.match) : null)
      if (au !== null && bu !== null && bu !== au) return bu - au
      if ((au !== null) !== (bu !== null)) return au !== null ? -1 : 1
      const ar = num(a.item.rank) ?? Number.MAX_SAFE_INTEGER
      const br = num(b.item.rank) ?? Number.MAX_SAFE_INTEGER
      if (ar !== br) return ar - br
      return a.idx - b.idx
    })

  if (openRanked.length > 0) {
    const { item, match } = openRanked[0]
    const usd = num(item.usd_per_clip) ?? (match ? expectedPerClip(match) : null)
    const topRate = match?.rates[0]?.usd ?? null
    return {
      id: match?.id ?? item.key ?? item.id,
      title: item.title,
      source: item.source || match?.source || '',
      url: match?.url ?? null,
      usdPerClip: usd,
      reason:
        text(item.reason) ??
        (match?.worth?.reason ||
          (usd !== null && usd > 0
            ? 'Highest expected payout among open campaigns'
            : topRate !== null
              ? `Pays up to $${topRate.toFixed(2)} per 1,000 views`
              : 'Open to join now')),
      rowId: match?.id ?? null
    }
  }
  const open = sortCampaignRows(
    rows.filter(
      (r) =>
        r.standing === 'open' &&
        !r.unfairRules &&
        r.marketplaceOff === null &&
        r.why.length === 0 &&
        !offMarketplaces?.has(r.source.toLowerCase())
    ),
    'expected'
  )
  const top = open[0]
  if (!top) return null
  const exp = expectedPerClip(top)
  const topRate = top.rates[0]?.usd ?? null
  return {
    id: top.id,
    title: top.title,
    source: top.source,
    url: top.url,
    usdPerClip: exp,
    reason:
      top.worth?.reason ||
      (exp !== null && exp > 0
        ? 'Highest expected payout among open campaigns'
        : topRate !== null
          ? `Pays up to $${topRate.toFixed(2)} per 1,000 views`
          : 'Open to join now'),
    rowId: top.id
  }
}


function collectUserSources(c: RawCampaign, status: RawStatus, botId: string, rowId: string): string[] {
  const fromMap = status.allowed_sources && typeof status.allowed_sources === 'object' ? status.allowed_sources : null
  const lists = [
    c.user_sources,
    c.allowed_sources,
    c.own_sources,
    fromMap?.[botId],
    fromMap?.[rowId]
  ]
  const out: string[] = []
  const seen = new Set<string>()
  for (const list of lists) {
    if (!Array.isArray(list)) continue
    for (const item of list) {
      const u = typeof item === 'string' ? item.trim() : ''
      if (u && !seen.has(u)) {
        seen.add(u)
        out.push(u)
      }
    }
  }
  return out
}

function cleanBriefItem(raw: Partial<CampaignBriefItem> | null | undefined, idx: number): CampaignBriefItem | null {
  if (!raw || typeof raw !== 'object') return null
  const rowNum = typeof raw.row === 'number' && Number.isFinite(raw.row) && raw.row >= 1 ? Math.floor(raw.row) : idx + 1
  const fullText = typeof raw.text === 'string' ? raw.text.trim() : ''
  const summaryRaw = typeof raw.summary === 'string' ? raw.summary.trim() : ''
  const summary = summaryRaw || fullText.split(/\r?\n/)[0]?.slice(0, 100) || ''
  if (!summary && !fullText) return null
  const item: CampaignBriefItem = {
    row: rowNum,
    text: fullText || summary,
    summary
  }
  if (typeof raw.platform === 'string' && raw.platform.trim()) {
    item.platform = raw.platform.trim().toLowerCase()
  }
  if (raw.approvable === true) {
    item.approvable = true
  }
  return item
}

export function normalizeBriefAnswer(
  raw: Partial<CampaignBriefAnswer> | null | undefined,
  fallbackCampaignId: string
): CampaignBriefAnswer {
  const cleanList = (list: unknown): CampaignBriefItem[] =>
    Array.isArray(list)
      ? list.map((item, i) => cleanBriefItem(item as Partial<CampaignBriefItem>, i)).filter((x): x is CampaignBriefItem => x !== null)
      : []
  return {
    campaign_id: typeof raw?.campaign_id === 'string' && raw.campaign_id.trim() ? raw.campaign_id.trim() : fallbackCampaignId,
    revision: typeof raw?.revision === 'string' ? raw.revision.trim() : '',
    blocker: typeof raw?.blocker === 'string' && raw.blocker.trim() ? raw.blocker.trim() : null,
    will_do: cleanList(raw?.will_do),
    will_check: cleanList(raw?.will_check),
    stops: cleanList(raw?.stops),
    payout_risks: cleanList(raw?.payout_risks)
  }
}

export function briefFromChecklist(
  campaignId: string,
  rows: RawChecklistRow[] | null | undefined,
  blocker: string | null = null
): CampaignBriefAnswer | null {
  if (!Array.isArray(rows) || rows.length === 0) return null
  const result: CampaignBriefAnswer = {
    campaign_id: campaignId,
    revision: '',
    blocker: blocker && blocker.trim() ? blocker.trim() : null,
    will_do: [],
    will_check: [],
    stops: [],
    payout_risks: []
  }
  const buckets: Record<string, keyof Pick<CampaignBriefAnswer, 'will_do' | 'will_check' | 'stops' | 'payout_risks'>> = {
    construction: 'will_do',
    limit: 'will_do',
    guidance: 'will_check',
    cannot: 'stops',
    review: 'stops',
    risk: 'payout_risks'
  }
  for (let i = 0; i < rows.length; i++) {
    const r = rows[i]
    if (!r || typeof r !== 'object') continue
    const cat = typeof r.category === 'string' ? r.category.trim().toLowerCase() : ''
    const bucket = buckets[cat]
    if (!bucket) continue
    const quote = typeof r.quote === 'string' ? r.quote.trim() : ''
    const reason = typeof r.reason === 'string' ? r.reason.trim() : ''
    const summary = (reason || quote).split(/\r?\n/)[0]?.slice(0, 100) || ''
    if (!summary && !quote) continue
    const item: CampaignBriefItem = {
      row: typeof r.number === 'number' && Number.isFinite(r.number) && r.number >= 1 ? Math.floor(r.number) : i + 1,
      text: quote || summary,
      summary
    }
    if (typeof r.platform === 'string' && r.platform.trim()) {
      item.platform = r.platform.trim().toLowerCase()
    }
    if (cat === 'review') {
      item.approvable = true
    }
    result[bucket].push(item)
  }
  if (!result.will_do.length && !result.will_check.length && !result.stops.length && !result.payout_risks.length) {
    return null
  }
  return result
}
