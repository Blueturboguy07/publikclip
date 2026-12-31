// What the chat knows: the bot's status, this app's campaign list, the accounts and the clips.
// Everything a block draws and everything a tool answers comes from here (CHAT-3).
import { cleanUntrustedText, wrapUntrustedData } from '../chat/untrusted'
import type { Account, OtherComputerAccount } from '../accounts/bridge'
import { campaignRows, sourceName, whyBlocked } from '../desk/campaigns'
import type { CampaignRow } from '../desk/campaigns'
import { clipRows, channels, isPosted, postKey } from '../desk/clips'
import type { Channel } from '../desk/clips'
import { toDesk, plural } from '../desk/model'
import type { Desk, Post } from '../desk/model'
import type { RawStatus } from '../desk/types'
import type { LoopOverview, MarketplaceCampaign, MarketplaceSubmissionRow } from '../types'
import type { CampaignFilter, ClipFilter } from './types'

export interface ChatData {
  status: RawStatus | null
  desk: Desk | null
  rows: CampaignRow[]
  posts: Post[]
  channels: Channel[]
  accounts: Account[]
  /** the accounts another computer posts from */
  others?: OtherComputerAccount[]
  now: number
  /** why nothing could be read, when nothing could */
  problem: string | null
}

export function buildData(input: {
  status: RawStatus | null
  market: MarketplaceCampaign[]
  reels: LoopOverview | null
  submissions: MarketplaceSubmissionRow[]
  accounts: Account[]
  /** the accounts another computer posts from */
  otherAccounts?: OtherComputerAccount[]
  now: number
  problem: string | null
  fileUrl: (path: string) => string
}): ChatData {
  const { status, now } = input
  const posts = clipRows(status, input.reels, input.submissions, input.fileUrl)
  const others = input.otherAccounts ?? []
  return {
    status,
    desk: status ? toDesk(status, now, input.problem ? 'failed' : 'ok') : null,
    rows: campaignRows(status, input.market, now),
    posts,
    channels: channels(posts, status, others).map((c) => {
      const other = others.find((a) => a.id === c.id)
      return other && c.views.total === null ? { ...c, views: { ...c.views, total: other.views } } : c
    }),
    accounts: input.accounts,
    others,
    now,
    problem: input.problem
  }
}

const norm = (s: string) => s.toLowerCase().replace(/\s+/g, ' ').trim()

export const isLink = (s: string) => /^https?:\/\/\S+$/i.test(s.trim())

/** CHAT-10: id, key, link, exact name, then a part of a name. Several answers mean the question was not clear. */
export function findCampaigns(query: string, data: ChatData): CampaignRow[] {
  const q = query.trim()
  if (!q) return []
  const byId = data.rows.filter((r) => [r.id, r.botId, r.marketId, r.app?.id].includes(q))
  if (byId.length) return byId.slice(0, 1)
  if (isLink(q)) {
    const key = postKey(q)
    return data.rows.filter((r) => key !== null && (postKey(r.url) === key || postKey(r.app?.url) === key)).slice(0, 1)
  }
  const n = norm(q)
  const exact = data.rows.filter((r) => norm(r.title) === n)
  if (exact.length) return exact
  return n.length < 3 ? [] : data.rows.filter((r) => norm(r.title).includes(n))
}

/** Every campaign whose full name stands inside a longer sentence, keeping the longest name when several match. */
export function campaignsIn(sentence: string, data: ChatData): CampaignRow[] {
  const n = norm(sentence)
  const hits = data.rows.filter((r) => r.title.length >= 4 && n.includes(norm(r.title)))
  if (!hits.length) return []
  const best = Math.max(...hits.map((r) => norm(r.title).length))
  return hits.filter((r) => norm(r.title).length === best)
}

/** A campaign id or key appearing as a token inside a sentence. */
export function campaignByIdIn(sentence: string, data: ChatData): CampaignRow | null {
  for (const raw of sentence.split(/\s+/)) {
    const token = raw.replace(/^[('"`\[]+|[)'"`,.;:!?\]}]+$/g, '')
    if (!token) continue
    const hit = data.rows.find((r) => [r.id, r.botId, r.marketId, r.app?.id].includes(token))
    if (hit) return hit
  }
  return null
}

/** why the campaign is blocked: the row's reasons, the bot's own blocker for the campaign, then the gate codes that add something */
export function blockersOf(row: CampaignRow, data: ChatData): string[] {
  const own = data.status?.campaigns?.find((c) => (c.key && c.key === row.id) || c.id === row.botId)?.blocked
  const all = [...new Set([...row.why, ...whyBlocked(own)])]
  const why = all.length > 1 ? all.filter((w) => w !== 'Reason unknown') : all
  const gates = (row.app?.gate_reasons ?? []).map((g) => cleanUntrustedText(g, 400).replace(/[_:]+/g, ' '))
  return [...why, ...new Set(gates.filter((g) => !why.some((w) => w.toLowerCase().includes(g.toLowerCase()))))]
}

export function findAccount(query: string | undefined, data: ChatData): string | null {
  if (!query) return null
  const bare = (s: string) => norm(s).replace(/^@/, '')
  const q = bare(query)
  return (
    data.channels.find((c) => bare(c.id) === q || bare(c.name) === q)?.id ??
    data.accounts.find((a) => bare(a.id) === q || bare(a.handle) === q)?.id ??
    data.others?.find((a) => bare(a.id) === q || bare(a.handle ?? '') === q || bare(a.display_name ?? '') === q)?.id ??
    null
  )
}

export function filterRows(data: ChatData, filter: CampaignFilter = 'all'): CampaignRow[] {
  const keep = {
    joined: (r: CampaignRow) => r.standing === 'works' || r.standing === 'joined',
    open: (r: CampaignRow) => r.standing === 'open',
    all: (r: CampaignRow) => r.standing !== 'closed'
  }[filter]
  return data.rows.filter(keep)
}

export function filterClips(data: ChatData, q: { campaign?: string; account?: string; state?: ClipFilter }): Post[] {
  const campaign = q.campaign ? findCampaigns(q.campaign, data)[0] : undefined
  if (q.campaign && !campaign) return []
  const account = q.account ? findAccount(q.account, data) : null
  if (q.account && !account) return []
  return data.posts
    .filter((p) => !campaign || p.campaignKey === campaign.id || p.campaignKey === campaign.botId || norm(p.campaign ?? '') === norm(campaign.title))
    .filter((p) => !account || p.account === account)
    .filter((p) =>
      q.state === 'ready' ? p.state === 'ready' || p.state === 'waiting'
      : q.state === 'held' ? p.state === 'held' || p.state === 'blocked'
      : q.state === 'made' ? p.state === 'made'
      : q.state === 'posted' ? isPosted(p)
      : true
    )
    .sort((a, b) => (Date.parse(b.postedAt ?? '') || 0) - (Date.parse(a.postedAt ?? '') || 0))
}

/** Views by the day a post went up, newest day last. Posts without a reading are counted apart. */
export function viewsByDay(data: ChatData, account: string | undefined, days: number) {
  const id = account ? findAccount(account, data) : null
  const start = new Date(data.now).setHours(0, 0, 0, 0)
  const out = Array.from({ length: days }, (_, i) => ({ day: new Date(start).setDate(new Date(start).getDate() - (days - 1 - i)), views: 0, posts: 0, unread: 0 }))
  for (const p of data.posts) {
    if (!isPosted(p) || (account && p.account !== id)) continue
    const t = Date.parse(p.postedAt ?? '')
    if (!Number.isFinite(t)) continue
    const day = out.find((d) => d.day === new Date(t).setHours(0, 0, 0, 0))
    if (!day) continue
    day.posts++
    if (p.views === null) day.unread++
    else day.views += p.views
  }
  return out
}

export interface Health {
  id: string
  name: string
  platform: string
  state: 'good' | 'low' | 'bad' | 'unknown'
  words: string
  reason: string | null
  views: number | null
  recent: number[]
}

export function healthOf(data: ChatData, account?: string): Health[] {
  const id = account ? findAccount(account, data) : null
  if (account && !id) return []
  const others = data.others ?? []
  const ids = new Set([
    ...data.channels.map((c) => c.id),
    ...data.accounts.map((a) => a.id),
    ...others.filter((a) => a.active_on_remote).map((a) => a.id)
  ])
  return [...ids]
    .filter((x) => !id || x === id)
    .map((x) => {
      const c = data.channels.find((y) => y.id === x)
      const a = data.accounts.find((y) => y.id === x)
      const other = others.find((y) => y.id === x)
      const reach = c?.reach ?? other?.reach
      const signedOut = a && /login|signed_out|expired|error|blocked|banned/i.test(a.state)
      const state: Health['state'] = signedOut || reach?.state === 'likely_shadowbanned' ? 'bad' : reach?.state === 'low' ? 'low' : reach?.state === 'ok' ? 'good' : 'unknown'
      return {
        id: x,
        name: c?.name ?? a?.handle ?? (other?.handle || other?.display_name || x),
        platform: c?.platform || a?.platform || other?.platform || '',
        state,
        words: signedOut ? 'Needs sign-in' : reach?.state === 'likely_shadowbanned' ? 'Likely shadowbanned' : reach?.state === 'low' ? 'Low reach' : reach?.state === 'ok' ? 'Healthy' : 'Reach unknown',
        reason: (signedOut ? a?.state_why : reach?.reason) || null,
        views: c?.views.total ?? a?.views ?? other?.views ?? null,
        recent: reach?.views ?? []
      }
    })
}

// ---------------------------------------------------------------- what the model reads

const clean = (s: string | null | undefined, max = 160) => (s ? cleanUntrustedText(s, max) : null)

const briefRow = (r: CampaignRow) => ({
  id: r.id,
  title: clean(r.title, 100),
  source: sourceName(r.source),
  standing: r.standing
})

function fullRow(r: CampaignRow, data: ChatData) {
  return {
    ...briefRow(r),
    bot_score: r.app?.score ?? null,
    bot_profit: r.worth ? { state: r.worth.state, usd_per_clip: r.worth.usd, chance_paid: r.worth.paid, reason: clean(r.worth.reason) } : null,
    blocked_because: blockersOf(r, data).map((w) => clean(w)),
    pay_per_1000: r.rates.map((x) => ({ platform: x.platform, usd: x.usd, views_needed: x.need })),
    max_usd_per_clip: r.maxPayout,
    budget_left_usd: r.budgetLeft,
    budget_total_usd: r.budgetTotal,
    ends_at: r.endsAt,
    rules: clean(r.rules ?? r.app?.brief_summary, 600),
    required_tags: (r.app?.required_tags ?? []).map((t) => clean(t, 40)),
    required_mentions: (r.app?.required_mentions ?? []).map((t) => clean(t, 40)),
    accounts: r.accounts.map((a) => ({ id: a.account, platform: a.platform, expected_usd: a.usd, ready_clips: a.ready, blocked: a.blocked.map((b) => clean(b)) })),
    this_app_has_footage: Boolean(r.app && r.app.source_footage_urls.length > 0)
  }
}

const briefClip = (p: Post) => ({
  id: p.clipId ?? p.id,
  title: clean(p.title, 80),
  account: p.account,
  campaign: clean(p.campaign, 80),
  state: p.state,
  views: p.views,
  posted_at: p.postedAt
})

export const TOOL_NAMES = new Set(['overview', 'money', 'accounts', 'campaigns', 'campaign', 'clips', 'views'])

/** CHAT-6: reads only. */
export function runTool(name: string, args: Record<string, unknown>, data: ChatData): { ok: boolean; label: string; result: unknown } {
  const s = (v: unknown) => (typeof v === 'string' ? v : undefined)
  if (!data.status && name !== 'accounts' && TOOL_NAMES.has(name)) {
    return { ok: false, label: 'Reading the bot', result: { error: data.problem ?? 'The bot has not been read yet.' } }
  }
  switch (name) {
    case 'overview':
      return {
        ok: true,
        label: 'Read today',
        result: { money: data.desk?.money, views: data.desk?.views, ready_clips: data.desk?.clips.ready, needs_owner: data.desk?.needs.map((n) => ({ what: clean(n.title), do: clean(n.act) })), status_time: data.status?.time ?? null }
      }
    case 'money':
      return { ok: true, label: 'Read the money', result: { money: data.desk?.money ?? null } }
    case 'accounts':
      return { ok: true, label: 'Checked the accounts', result: healthOf(data).map((h) => ({ id: h.id, platform: h.platform, health: h.words, reason: clean(h.reason), views: h.views })) }
    case 'campaigns': {
      const filter = args.filter === 'joined' || args.filter === 'open' ? args.filter : 'all'
      const rows = filterRows(data, filter)
      return { ok: true, label: `Listed ${plural(rows.length, 'campaign')}`, result: { total: rows.length, campaigns: rows.slice(0, 25).map(briefRow) } }
    }
    case 'campaign': {
      const found = findCampaigns(s(args.query) ?? '', data)
      if (!found.length) return { ok: false, label: 'Looked for the campaign', result: { error: 'No campaign matches. The bot has not seen it.' } }
      return found.length === 1
        ? { ok: true, label: `Read ${found[0].title.slice(0, 60)}`, result: fullRow(found[0], data) }
        : { ok: true, label: 'Found several campaigns', result: { several: found.slice(0, 8).map(briefRow) } }
    }
    case 'clips': {
      const list = filterClips(data, { campaign: s(args.campaign), account: s(args.account), state: args.state as ClipFilter | undefined })
      return { ok: true, label: `Read ${plural(list.length, 'clip')}`, result: { total: list.length, clips: list.slice(0, 20).map(briefClip) } }
    }
    case 'views': {
      const days = args.days === 14 || args.days === 30 ? args.days : 7
      return {
        ok: true,
        label: `Read ${days} days of views`,
        result: viewsByDay(data, s(args.account), days).map((d) => ({ day: new Date(d.day).toDateString(), views_of_posts_made_that_day: d.views, posts: d.posts, posts_without_a_reading: d.unread }))
      }
    }
    default:
      return { ok: false, label: 'Unknown request', result: { error: 'There is no such tool.' } }
  }
}

export const wrapResult = (name: string, result: unknown) => wrapUntrustedData(`tool:${name.replace(/[^a-z_]/gi, '')}`, JSON.stringify(result ?? null), 8000)

/** the little the model starts with; the rest it asks for */
export function factsOf(data: ChatData): Record<string, unknown> {
  return {
    today: new Date(data.now).toDateString(),
    status_time: data.status?.time ?? null,
    bot_problem: data.problem,
    money: data.desk?.money ?? null,
    accounts: healthOf(data).slice(0, 20).map((h) => ({ id: h.id, platform: h.platform, health: h.words })),
    campaigns: filterRows(data).slice(0, 30).map(briefRow),
    needs_owner: data.desk?.needs.slice(0, 8).map((n) => clean(n.title)) ?? []
  }
}

export const TOOL_GUIDE = [
  { tools: ['overview {}', 'money {}', 'accounts {}', 'campaigns {filter?: joined|open|all}', 'campaign {query: name, id or link}', 'clips {campaign?, account?, state?: ready|posted|held|made}', 'views {account?, days?: 7|14|30}'] },
  {
    blocks: [
      'overview {}', 'money {}', 'health {account?}', 'campaign {campaign: id}', 'campaign_list {filter?}', 'compare {campaigns: [2 to 4 ids]}',
      'clips {campaign?, account?, state?}', 'views {account?, days?}', 'steps {items: [{label, state: done|now|todo|blocked}]}',
      'choices {options: [{label, say}]}', 'action {action: join|work|skip|make_clips|queue|post_now|add_campaign|connect_account|connect_ai, campaign?, clip?, account?}'
    ]
  }
]
