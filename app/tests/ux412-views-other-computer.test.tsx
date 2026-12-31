// @vitest-environment jsdom
/**
 * Specification-derived screen tests for UX412 and UX413 (Views across computers).
 * Sources: docs/INVARIANTS.md (UX400-UX413).
 *
 * Renders the real <App /> and navigates by pressing Views, backed by a stand-in
 * Tauri IPC bridge that answers like the real bot. Expected numbers are computed
 * independently from the rule text without calling product view helpers directly.
 * Fixed fast-check seed: 20261228.
 */
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as fc from 'fast-check'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const ipc = vi.hoisted(() => ({ invoke: vi.fn() }))

vi.mock('@tauri-apps/api/core', async (original) => ({
  ...(await original<typeof import('@tauri-apps/api/core')>()),
  invoke: ipc.invoke,
  isTauri: () => true
}))
vi.mock('@tauri-apps/api/event', () => ({ listen: async () => () => {} }))
vi.mock('@tauri-apps/api/window', () => ({
  getCurrentWindow: () => ({ onDragDropEvent: async () => () => {}, listen: async () => () => {} })
}))
vi.mock('@tauri-apps/api/webview', () => ({
  getCurrentWebview: () => ({ onDragDropEvent: async () => () => {} })
}))

import App from '../src/App'
import type {
  Account,
  OtherComputerAccount,
  OtherComputerStatusSuccess
} from '../src/accounts/bridge'
import { refreshBotApp, refreshOtherComputer } from '../src/accounts/useBotApp'
import type {
  RawStatus,
  ViewsAccountSummary,
  ViewsListResponse,
  ViewsRefreshRowResult,
  ViewsRefreshState,
  ViewsRow,
  ViewsSort,
  ViewsTotals
} from '../src/desk/types'

// ---------------------------------------------------------------------------
// Independent specification oracle (derived directly from UX400-UX413 text)
// ---------------------------------------------------------------------------

function specExtractVideoId(platform: string, rawUrl: string): string | null {
  const trimmed = rawUrl.trim()
  if (!trimmed) return null
  try {
    const u = new URL(trimmed)
    const host = u.hostname.toLowerCase().replace(/^www\./, '').replace(/^m\./, '')
    const parts = u.pathname.split('/').filter(Boolean)
    const plat = platform.toLowerCase()
    if (plat === 'youtube' || host === 'youtube.com' || host === 'youtu.be') {
      if (host === 'youtu.be' && parts[0]) return parts[0]
      if (parts[0] === 'shorts' && parts[1]) return parts[1]
      if (parts[0] === 'embed' && parts[1]) return parts[1]
      const v = u.searchParams.get('v')
      if (v) return v
    }
    if (plat === 'instagram' || host.endsWith('instagram.com')) {
      if ((parts[0] === 'reel' || parts[0] === 'reels' || parts[0] === 'p') && parts[1]) {
        return parts[1]
      }
    }
    if (plat === 'tiktok' || host.endsWith('tiktok.com')) {
      const idx = parts.indexOf('video')
      if (idx >= 0 && parts[idx + 1]) return parts[idx + 1]
    }
    return `${host}${u.pathname.replace(/\/+$/, '')}`
  } catch {
    return trimmed
  }
}

function specKey(post: { platform: string; url?: string | null; id?: number | string | null }): string {
  const plat = post.platform.toLowerCase()
  const vid = post.url ? specExtractVideoId(plat, post.url) : null
  if (vid) return `${plat}:${vid}`
  return `${plat}:id:${String(post.id ?? '')}`
}

function specMerge<T extends { platform: string; url?: string | null; id?: number | string | null }>(
  local: T[],
  remote: T[]
): T[] {
  const localKeys = new Set(local.map(specKey))
  return [...local, ...remote.filter((o) => !localKeys.has(specKey(o)))]
}

function specSum(rows: Array<{ views: number | null; earned_usd?: number | null }>) {
  let views = 0
  let viewsRead = 0
  let earnings = 0
  for (const r of rows) {
    if (r.views !== null) {
      views += r.views
      viewsRead += 1
    }
    if (r.earned_usd != null) {
      earnings += r.earned_usd
    }
  }
  return {
    posts: rows.length,
    viewsRead,
    views,
    earningsUsd: Math.round(earnings * 100) / 100
  }
}

const INT_FMT = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 })
function fmtInt(n: number): string {
  return INT_FMT.format(n)
}

function specAccountChipLabel(platform: string, handle: string): string {
  const bare = handle.replace(/^@+/, '')
  return platform.toLowerCase() === 'instagram' ? `@${bare}` : bare
}

function specMetricViewsLabel(posts: number, viewsRead: number, views: number): string {
  if (posts === 0) return '0'
  if (viewsRead === 0) return 'Unknown'
  return fmtInt(views)
}

const USD_FMT = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2
})

function specUsd(n: number): string {
  return USD_FMT.format(n)
}

function specReadAgeLine(isoTimes: Array<string | null | undefined>, nowMs: number): string {
  let newestMs: number | null = null
  for (const iso of isoTimes) {
    if (!iso) continue
    const t = Date.parse(iso)
    if (!Number.isFinite(t)) continue
    if (newestMs === null || t > newestMs) newestMs = t
  }
  if (newestMs === null) return 'Not read yet'
  const mins = Math.max(0, (nowMs - newestMs) / 60_000)
  if (mins < 1) return 'Read just now'
  if (mins < 60) return `Read ${Math.floor(mins)} min ago`
  if (mins < 48 * 60) return `Read ${Math.floor(mins / 60)} h ago`
  const days = Math.floor(mins / 1440)
  return `Read ${days} ${days === 1 ? 'day' : 'days'} ago`
}

function specPostCountLabel(viewsRead: number, posts: number): string {
  const postWord = posts === 1 ? 'post' : 'posts'
  if (viewsRead < posts) {
    return `${fmtInt(viewsRead)} of ${fmtInt(posts)} ${postWord} read`
  }
  return `${fmtInt(posts)} ${postWord}`
}

// ---------------------------------------------------------------------------
// Stand-in Tauri + Bot bridge (answers like the real Python bot & Tauri IPC)
// ---------------------------------------------------------------------------

interface BotCall {
  verb: string
  args: string[]
}

interface ViewsListQuery {
  account: string | null
  offset: number
  limit: number
  sort: ViewsSort
}

interface BridgeState {
  localAccounts: Account[]
  localPosts: ViewsRow[]
  remoteStatus: OtherComputerStatusSuccess
  refreshState: ViewsRefreshState
  botCalls: BotCall[]
  onViewsList?: (query: ViewsListQuery, defaultReply: () => ViewsListResponse) => Promise<ViewsListResponse> | ViewsListResponse
  onViewsRefresh?: (args: string[]) => Promise<Record<string, unknown>> | Record<string, unknown>
  onOtherComputerStatus?: (refresh: boolean) => Promise<OtherComputerStatusSuccess> | OtherComputerStatusSuccess
}

let bridge: BridgeState

function parseFlags(args: string[]): Record<string, string | boolean> {
  const out: Record<string, string | boolean> = {}
  for (let i = 0; i < args.length; i++) {
    const token = String(args[i])
    if (!token.startsWith('--')) continue
    const key = token.slice(2)
    const next = args[i + 1]
    if (next === undefined || String(next).startsWith('--')) {
      out[key] = true
    } else {
      out[key] = String(next)
      i += 1
    }
  }
  return out
}

function idleRefreshState(): ViewsRefreshState {
  return {
    run_id: null,
    pid: null,
    running: false,
    account: null,
    started_at: null,
    updated_at: null,
    finished_at: null,
    total: 0,
    checked: 0,
    updated: 0,
    skipped_fresh: 0,
    failed: 0,
    offline: 0,
    stopped_reason: null,
    message: null,
    results: {}
  }
}

function unconfiguredRemote(): OtherComputerStatusSuccess {
  return {
    ok: true,
    configured: false,
    source: null,
    computer: null,
    status_time: null,
    fetched_at: null,
    age_minutes: null,
    stale: false,
    offline: false,
    refreshed: false,
    refresh_error: null,
    accounts: [],
    posts: [],
    totals: null
  }
}

function neverReadRemote(computer = 'Studio PC'): OtherComputerStatusSuccess {
  return {
    ok: true,
    configured: true,
    source: { kind: 'folder', name: computer, url: null, branch: null, path: '/tmp/studio-pc' },
    computer,
    status_time: null,
    fetched_at: null,
    age_minutes: null,
    stale: false,
    offline: false,
    refreshed: false,
    refresh_error: null,
    accounts: [],
    posts: [],
    totals: null
  }
}

function makeLocalAccount(id: string, platform: 'youtube' | 'instagram' | 'tiktok', handle: string): Account {
  return {
    id,
    platform,
    handle,
    state: 'connected',
    state_why: null,
    active: true,
    posting: false,
    posts_today: 0,
    daily_cap: 5,
    views: null,
    next_slot_at: null,
    last_checked_at: new Date().toISOString()
  }
}

function makeLocalRow(overrides: Partial<ViewsRow> & { id: number; title: string }): ViewsRow {
  const platform = overrides.platform ?? 'youtube'
  const account = overrides.account ?? 'mac_yt'
  const handle = overrides.handle ?? account
  const url =
    overrides.url ??
    (platform === 'youtube'
      ? `https://www.youtube.com/watch?v=locVid${overrides.id}`
      : platform === 'instagram'
        ? `https://www.instagram.com/reel/locReel${overrides.id}/`
        : `https://www.tiktok.com/@${handle}/video/74000000000000${String(overrides.id).padStart(5, '0')}`)
  const views = 'views' in overrides ? (overrides.views ?? null) : 1000
  const viewsAt = 'views_at' in overrides ? (overrides.views_at ?? null) : new Date(Date.now() - 10 * 60_000).toISOString()
  return {
    account,
    handle,
    platform,
    campaign: 'Creator Fund',
    campaign_key: 'creator-fund',
    warmup: false,
    unpaid: false,
    url,
    status: 'posted',
    posted_at: new Date(Date.now() - 2 * 3600_000).toISOString(),
    views,
    views_at: viewsAt,
    prev_views: null,
    views_delta: null,
    likes: null,
    comments: null,
    engagement_pct: null,
    engagement_likes_only: false,
    min_engagement_pct: null,
    min_engagement_source: null,
    engagement_status: 'unknown',
    offline: false,
    read_error: null,
    read_at: viewsAt,
    need: null,
    est_usd: null,
    est_payable_usd: null,
    net_usd: null,
    paid_usd: null,
    earned_usd: 0,
    market_status: null,
    payout_status: null,
    submission: null,
    rejection_note: null,
    thumb_url: null,
    ...overrides
  }
}

interface RemotePostInput {
  id: number
  account: string
  handle: string
  platform: 'youtube' | 'instagram' | 'tiktok'
  title: string
  url: string
  posted_at?: string
  views: number | null
  views_at?: string | null
  campaign?: string | null
  paid_usd?: number | null
  net_usd?: number | null
  est_usd?: number | null
  est_payable_usd?: number | null
  need?: number | null
  warmup?: boolean
  unpaid?: boolean
  market_status?: string | null
  payout_status?: string | null
  likes?: number | null
  computer?: string
}

function makeRemotePostRecord(p: RemotePostInput): Record<string, unknown> {
  const computer = p.computer ?? 'Studio PC'
  const viewsAt = 'views_at' in p ? (p.views_at ?? null) : new Date(Date.now() - 15 * 60_000).toISOString()
  return {
    id: p.id,
    account: p.account,
    handle: p.handle,
    platform: p.platform,
    title: p.title,
    campaign: p.campaign !== undefined ? p.campaign : 'Creator Fund',
    status: 'posted',
    url: p.url,
    posted_at: p.posted_at ?? new Date(Date.now() - 3 * 3600_000).toISOString(),
    views: p.views,
    views_at: viewsAt,
    paid_usd: p.paid_usd ?? null,
    net_usd: p.net_usd ?? null,
    est_usd: p.est_usd ?? null,
    est_payable_usd: p.est_payable_usd ?? null,
    need: p.need ?? null,
    min_views: p.need ?? null,
    warmup: p.warmup ?? false,
    unpaid: p.unpaid ?? false,
    market_status: p.market_status ?? null,
    payout_status: p.payout_status ?? null,
    submission: null,
    likes: p.likes ?? null,
    computer,
    read_only: true
  }
}

function makeRemoteStatus(opts: {
  computer?: string
  posts?: Record<string, unknown>[]
  accounts?: OtherComputerAccount[]
  totals?: OtherComputerStatusSuccess['totals']
  statusTime?: string | null
  fetchedAt?: string | null
  ageMinutes?: number | null
  stale?: boolean
  offline?: boolean
  refreshed?: boolean
  refreshError?: string | null
}): OtherComputerStatusSuccess {
  const computer = opts.computer ?? 'Studio PC'
  const statusTime = opts.statusTime !== undefined ? opts.statusTime : new Date(Date.now() - 5 * 60_000).toISOString()
  const fetchedAt = opts.fetchedAt !== undefined ? opts.fetchedAt : statusTime
  const posts = opts.posts ?? []

  let accounts = opts.accounts
  if (!accounts) {
    const byId = new Map<string, OtherComputerAccount>()
    for (const p of posts) {
      const id = String(p.account ?? '')
      if (!id) continue
      const existing = byId.get(id)
      const pv = typeof p.views === 'number' ? p.views : null
      if (existing) {
        existing.posts_count += 1
        if (pv !== null) existing.views = (existing.views ?? 0) + pv
      } else {
        const handle = typeof p.handle === 'string' ? p.handle : id
        byId.set(id, {
          id,
          platform: String(p.platform ?? 'youtube'),
          handle,
          display_name: `@${handle.replace(/^@+/, '')}`,
          computer,
          state: 'connected',
          state_why: null,
          active_on_remote: true,
          posts_today: 0,
          last_post_at: typeof p.posted_at === 'string' ? p.posted_at : null,
          views: pv,
          posts_count: 1,
          url: null,
          read_only: true
        })
      }
    }
    accounts = [...byId.values()]
  }

  return {
    ok: true,
    configured: true,
    source: { kind: 'folder', name: computer, url: null, branch: null, path: '/tmp/studio-pc' },
    computer,
    status_time: statusTime,
    fetched_at: fetchedAt,
    age_minutes: opts.ageMinutes !== undefined ? opts.ageMinutes : 5,
    stale: opts.stale ?? false,
    offline: opts.offline ?? false,
    refreshed: opts.refreshed ?? true,
    refresh_error: opts.refreshError ?? null,
    accounts,
    posts,
    totals: opts.totals ?? null
  }
}

function botSortRows(rows: ViewsRow[], sort: ViewsSort): ViewsRow[] {
  const copy = [...rows]
  const numDesc = (a: number | null, b: number | null): number => {
    if (a === null && b === null) return 0
    if (a === null) return 1
    if (b === null) return -1
    return b - a
  }
  const timeDesc = (a: string | null, b: string | null): number => {
    const ta = a ? Date.parse(a) : Number.NaN
    const tb = b ? Date.parse(b) : Number.NaN
    const fa = Number.isFinite(ta)
    const fb = Number.isFinite(tb)
    if (!fa && !fb) return 0
    if (!fa) return 1
    if (!fb) return -1
    return tb - ta
  }
  copy.sort((a, b) => {
    if (sort === 'views') {
      return numDesc(a.views, b.views) || timeDesc(a.posted_at, b.posted_at) || b.id - a.id
    }
    if (sort === 'newest') {
      return timeDesc(a.posted_at, b.posted_at) || b.id - a.id
    }
    if (sort === 'earnings') {
      return numDesc(a.earned_usd, b.earned_usd) || numDesc(a.views, b.views) || b.id - a.id
    }
    if (sort === 'likes') {
      return numDesc(a.likes, b.likes) || numDesc(a.views, b.views) || timeDesc(a.posted_at, b.posted_at) || b.id - a.id
    }
    if (sort === 'engagement') {
      return (
        numDesc(a.engagement_pct, b.engagement_pct) ||
        numDesc(a.views, b.views) ||
        timeDesc(a.posted_at, b.posted_at) ||
        b.id - a.id
      )
    }
    // account
    return (
      a.account.toLowerCase().localeCompare(b.account.toLowerCase()) ||
      numDesc(a.views, b.views) ||
      timeDesc(a.posted_at, b.posted_at) ||
      b.id - a.id
    )
  })
  return copy
}

function botSummarize(rows: ViewsRow[]): ViewsTotals {
  const s = specSum(rows)
  let latest: string | null = null
  for (const r of rows) {
    if (r.views_at && (!latest || r.views_at > latest)) latest = r.views_at
  }
  return {
    posts: s.posts,
    views_read: s.viewsRead,
    views: s.views,
    views_at: latest,
    earnings_usd: s.earningsUsd
  }
}

function buildViewsListReply(query: ViewsListQuery): ViewsListResponse {
  const all = bridge.localPosts
  const buckets = new Map<string, ViewsRow[]>()
  for (const a of bridge.localAccounts) {
    buckets.set(a.id, [])
  }
  for (const r of all) {
    const list = buckets.get(r.account) ?? []
    list.push(r)
    buckets.set(r.account, list)
  }
  const accountsOut: ViewsAccountSummary[] = [...buckets.keys()]
    .sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()))
    .map((aid) => {
      const list = buckets.get(aid) ?? []
      const acc = bridge.localAccounts.find((a) => a.id === aid)
      return {
        account: aid,
        handle: acc?.handle ?? list[0]?.handle ?? aid,
        platform: acc?.platform ?? list[0]?.platform ?? 'youtube',
        ...botSummarize(list)
      }
    })

  const filtered = query.account ? all.filter((r) => r.account === query.account) : all
  const sorted = botSortRows(filtered, query.sort)
  const page = sorted.slice(query.offset, query.offset + query.limit)
  return {
    ok: true,
    posts: page,
    total: sorted.length,
    offset: query.offset,
    limit: query.limit,
    has_more: query.offset + page.length < sorted.length,
    sort: query.sort,
    account: query.account,
    accounts: accountsOut,
    totals: botSummarize(sorted),
    refresh: bridge.refreshState
  }
}

function installStandInBridge() {
  const win = window as unknown as Record<string, unknown>
  win.isTauri = true
  win.__TAURI_INTERNALS__ = {
    metadata: { currentWindow: { label: 'main' }, currentWebview: { label: 'main', windowLabel: 'main' } },
    transformCallback: () => 1,
    unregisterCallback: () => {},
    convertFileSrc: (v: string) => v,
    invoke: (...args: unknown[]) => ipc.invoke(...args)
  }
  ipc.invoke.mockImplementation(async (cmd: string, payload?: Record<string, unknown>) => {
    if (cmd === 'get_setup_state') return { has_gemini_key: true, onboarded: true }
    if (cmd === 'list_job_dirs') return []
    if (cmd === 'publik_status') return { signed_in: true, balance_micros: 5_000_000, api_url: 'https://publik.example' }
    if (cmd === 'ai_engine') {
      return { ok: true, engine: 'publik', claude_installed: true, has_gemini_key: true, bot: null }
    }
    if (cmd === 'check_ollama') return { running: false, models: [] }
    if (cmd === 'research_status') return { available: true, home: '/tmp/made-up' }
    if (cmd === 'research_tool') return { ok: true, last_run: null, cooldowns: [], suggestions: [] }
    if (cmd === 'desk_read') {
      const status: RawStatus = {
        time: new Date().toISOString(),
        accounts: bridge.localAccounts.map((a) => ({ account: a.id, platform: a.platform, handle: a.handle })),
        posts: bridge.localPosts.map((r) => ({
          id: r.id,
          account: r.account,
          handle: r.handle,
          platform: r.platform,
          title: r.title,
          campaign: r.campaign,
          url: r.url,
          status: r.status,
          posted_at: r.posted_at ?? undefined,
          views: r.views,
          views_at: r.views_at,
          likes: r.likes,
          earned_usd: r.earned_usd,
          paid_usd: r.paid_usd,
          est_usd: r.est_usd,
          need: r.need,
          warmup: r.warmup
        }))
      }
      return { ok: true, source: 'local', status }
    }
    if (cmd === 'bot_app') {
      const verb = String(payload?.verb ?? '')
      const args = Array.isArray(payload?.args) ? (payload.args as string[]) : []
      bridge.botCalls.push({ verb, args: [...args] })
      const flags = parseFlags(args)

      if (verb === 'status') {
        return {
          ok: true,
          bot: { installed: true, running: false, pid: null, posting_on: false },
          llm: 'publik',
          accounts: bridge.localAccounts.map((a) => ({ ...a })),
          desk: { time: new Date().toISOString(), accounts: [], posts: [] }
        }
      }
      if (verb === 'other-computer-status') {
        const refresh = Boolean(flags.refresh)
        if (bridge.onOtherComputerStatus) return await bridge.onOtherComputerStatus(refresh)
        return bridge.remoteStatus
      }
      if (verb === 'views-list') {
        const query: ViewsListQuery = {
          account: typeof flags.account === 'string' && flags.account ? flags.account : null,
          offset: typeof flags.offset === 'string' ? Number(flags.offset) : 0,
          limit: typeof flags.limit === 'string' ? Number(flags.limit) : 200,
          sort: (typeof flags.sort === 'string' ? flags.sort : 'views') as ViewsSort
        }
        if (bridge.onViewsList) {
          return await bridge.onViewsList(query, () => buildViewsListReply(query))
        }
        return buildViewsListReply(query)
      }
      if (verb === 'views-refresh') {
        if (bridge.onViewsRefresh) return await bridge.onViewsRefresh(args)
        return {
          ok: true,
          started: true,
          already_running: false,
          ...bridge.refreshState
        }
      }
      if (verb === 'views-refresh-status') {
        return { ok: true, ...bridge.refreshState }
      }
      if (verb === 'browser-status') {
        return {
          ok: true,
          ready: true,
          browser_kind: 'chromium',
          browser_label: 'Chromium',
          headless_checks: true,
          visible_window_reason: '',
          visible_window_note: ''
        }
      }
      return { ok: true }
    }
    return null
  })
}

function deferred<T>() {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

// ---------------------------------------------------------------------------
// Screen navigation & DOM inspection helpers (strictly reading what is on screen)
// ---------------------------------------------------------------------------

async function openViewsScreen() {
  await refreshBotApp()
  await refreshOtherComputer(true)
  const user = userEvent.setup()
  render(<App />)
  const nav = await screen.findByRole('navigation', { name: 'Screens' })
  const viewsBtn = within(nav).getByRole('button', { name: 'Views' })
  await user.click(viewsBtn)
  const section = await screen.findByLabelText('Views')
  await waitFor(() => {
    expect(within(section).queryByLabelText('Loading views')).toBeNull()
  })
  return { user, section }
}

function readTopViewsMetric(section: HTMLElement): { value: string; sub: string } {
  const metricCards = Array.from(section.querySelectorAll('.vw-metric'))
  const viewsCard = metricCards.find((el) => el.querySelector('dt')?.textContent?.trim() === 'Views')
  if (!viewsCard) throw new Error('Views metric card not found on screen')
  const dds = Array.from(viewsCard.querySelectorAll('dd'))
  return {
    value: dds[0]?.textContent?.trim() ?? '',
    sub: dds[1]?.textContent?.trim() ?? ''
  }
}

function readTopEarnedMetric(section: HTMLElement): { value: string; sub: string } {
  const metricCards = Array.from(section.querySelectorAll('.vw-metric'))
  const earnedCard = metricCards.find((el) => el.querySelector('dt')?.textContent?.trim() === 'Earned')
  if (!earnedCard) throw new Error('Earned metric card not found on screen')
  const dds = Array.from(earnedCard.querySelectorAll('dd'))
  return {
    value: dds[0]?.textContent?.trim() ?? '',
    sub: dds[1]?.textContent?.trim() ?? ''
  }
}

function readAccountChips(section: HTMLElement): HTMLButtonElement[] {
  const group = within(section).queryByRole('group', { name: 'Filter by account' })
  if (!group) return []
  return Array.from(group.querySelectorAll('button'))
}

function readTableRows(section: HTMLElement): HTMLTableRowElement[] {
  return Array.from(section.querySelectorAll('tbody tr.vw-row'))
}

function findRowByTitle(section: HTMLElement, title: string): HTMLTableRowElement {
  const row = readTableRows(section).find((tr) => tr.textContent?.includes(title))
  if (!row) throw new Error(`Row with title "${title}" not found on screen`)
  return row
}

async function clickLoadMoreUntilDone(user: ReturnType<typeof userEvent.setup>, section: HTMLElement) {
  for (let guard = 0; guard < 10; guard++) {
    const btn = within(section).queryByRole('button', { name: /load more/i })
    if (!btn) break
    await user.click(btn)
    await waitFor(() => {
      const still = within(section).queryByRole('button', { name: /loading/i })
      expect(still).toBeNull()
    })
  }
}

// ---------------------------------------------------------------------------
// Lifecycle
// ---------------------------------------------------------------------------

beforeEach(async () => {
  localStorage.clear()
  bridge = {
    localAccounts: [],
    localPosts: [],
    remoteStatus: unconfiguredRemote(),
    refreshState: idleRefreshState(),
    botCalls: []
  }
  installStandInBridge()
  // Reset module-level cache in useBotApp cleanly before each test.
  await refreshOtherComputer(true)
  bridge.botCalls.length = 0
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

// ---------------------------------------------------------------------------
// UX412 & UX413 Tests
// ---------------------------------------------------------------------------

describe('UX412 and UX413 Views across computers', () => {
  // 1. Local 0 posts, other computer has several posts on several accounts
  it('1. UX412: shows other computer posts, totals, and account chips when this Mac has 0 posts, without empty message', async () => {
    const remoteInputs: RemotePostInput[] = [
      {
        id: 501,
        account: 'pc_yt',
        handle: 'studioyt',
        platform: 'youtube',
        title: 'Studio YT Launch',
        url: 'https://www.youtube.com/watch?v=stuYT000001',
        views: 12400,
        paid_usd: 15,
        market_status: 'approved'
      },
      {
        id: 502,
        account: 'pc_yt',
        handle: 'studioyt',
        platform: 'youtube',
        title: 'Studio YT Followup',
        url: 'https://www.youtube.com/shorts/stuYT000002',
        views: 3600,
        paid_usd: 4.5,
        market_status: 'approved'
      },
      {
        id: 503,
        account: 'pc_ig',
        handle: 'studioig',
        platform: 'instagram',
        title: 'Studio IG Reel',
        url: 'https://www.instagram.com/reel/stuIG000003/',
        views: 8250,
        paid_usd: 0,
        warmup: true
      },
      {
        id: 504,
        account: 'pc_tt',
        handle: 'studiott',
        platform: 'tiktok',
        title: 'Studio TT Cut',
        url: 'https://www.tiktok.com/@studiott/video/7400000000000000504',
        views: 4150,
        paid_usd: 2.25,
        market_status: 'approved'
      }
    ]
    bridge.localAccounts = []
    bridge.localPosts = []
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      posts: remoteInputs.map(makeRemotePostRecord)
    })

    const expectedAll = specSum(remoteInputs.map((p) => ({ views: p.views, earned_usd: p.paid_usd ?? 0 })))
    const expectedByHandle = new Map<string, number>([
      [specAccountChipLabel('youtube', 'studioyt'), 12400 + 3600],
      [specAccountChipLabel('instagram', 'studioig'), 8250],
      [specAccountChipLabel('tiktok', 'studiott'), 4150]
    ])

    const { section } = await openViewsScreen()

    // Empty message must NOT be shown.
    expect(within(section).queryByText(/no posts online yet/i)).toBeNull()

    // Top metric totals match independent sums.
    const top = readTopViewsMetric(section)
    expect(top.value).toBe(fmtInt(expectedAll.views))
    expect(top.sub).toBe(specPostCountLabel(expectedAll.viewsRead, expectedAll.posts))

    // All accounts chip and each remote account chip match.
    const chips = readAccountChips(section)
    const allChip = chips.find((c) => c.textContent?.includes('All accounts'))
    expect(allChip).toBeTruthy()
    expect(allChip?.textContent).toContain(fmtInt(expectedAll.views))
    expect(allChip?.textContent).toContain(`(${expectedAll.posts})`)

    for (const [handle, acctViews] of expectedByHandle.entries()) {
      const chip = chips.find((c) => c.textContent?.includes(handle))
      expect(chip, `Expected account chip for ${handle}`).toBeTruthy()
      expect(chip?.textContent).toContain(fmtInt(acctViews))
    }

    // All 4 remote rows are rendered with matching view counts.
    const rows = readTableRows(section)
    expect(rows).toHaveLength(4)
    for (const p of remoteInputs) {
      const tr = findRowByTitle(section, p.title)
      expect(tr.textContent).toContain(fmtInt(p.views!))
    }
  })

  // 2. Duplicate video across both computers counted once, keeping this computer's row
  it('2. UX412: counts same video on both computers once (exact link and www/shorts/youtu.be variations) and keeps this computer row', async () => {
    bridge.localAccounts = [
      makeLocalAccount('mac_yt', 'youtube', 'macyt'),
      makeLocalAccount('mac_ig', 'instagram', 'macig')
    ]
    const localRows: ViewsRow[] = [
      makeLocalRow({
        id: 101,
        account: 'mac_yt',
        handle: 'macyt',
        platform: 'youtube',
        title: 'Local Exact Same Link',
        url: 'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
        views: 5000
      }),
      makeLocalRow({
        id: 102,
        account: 'mac_yt',
        handle: 'macyt',
        platform: 'youtube',
        title: 'Local Shorts Form',
        url: 'https://youtube.com/shorts/AbCdEf12345',
        views: 7200
      }),
      makeLocalRow({
        id: 103,
        account: 'mac_yt',
        handle: 'macyt',
        platform: 'youtube',
        title: 'Local YoutuBe Shortlink',
        url: 'https://youtu.be/ZzYyXx99887',
        views: 2000
      }),
      makeLocalRow({
        id: 104,
        account: 'mac_ig',
        handle: 'macig',
        platform: 'instagram',
        title: 'Local Unique Reel',
        url: 'https://www.instagram.com/reel/CxYz98765/',
        views: 1800
      })
    ]
    const remoteInputs: RemotePostInput[] = [
      {
        id: 9001,
        account: 'pc_yt',
        handle: 'pcyt',
        platform: 'youtube',
        title: 'Remote Duplicate Exact',
        url: 'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
        views: 4900
      },
      {
        id: 9002,
        account: 'pc_yt',
        handle: 'pcyt',
        platform: 'youtube',
        title: 'Remote Duplicate Watch Form',
        url: 'https://www.youtube.com/watch?v=AbCdEf12345&t=3',
        views: 7100
      },
      {
        id: 9003,
        account: 'pc_yt',
        handle: 'pcyt',
        platform: 'youtube',
        title: 'Remote Duplicate Shorts Form',
        url: 'https://www.youtube.com/shorts/ZzYyXx99887?feature=share',
        views: 1950
      },
      {
        id: 9004,
        account: 'pc_tt',
        handle: 'pctt',
        platform: 'tiktok',
        title: 'Remote Unique TikTok',
        url: 'https://www.tiktok.com/@pctt/video/7400000000000009004',
        views: 3100
      }
    ]

    bridge.localPosts = localRows
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      posts: remoteInputs.map(makeRemotePostRecord)
    })

    const merged = specMerge(
      localRows.map((r) => ({ platform: r.platform, url: r.url, id: r.id, views: r.views })),
      remoteInputs.map((r) => ({ platform: r.platform, url: r.url, id: r.id, views: r.views }))
    )
    const expected = specSum(merged)
    expect(expected.posts).toBe(5)
    expect(expected.views).toBe(5000 + 7200 + 2000 + 1800 + 3100)

    const { section } = await openViewsScreen()

    const top = readTopViewsMetric(section)
    expect(top.value).toBe(fmtInt(expected.views))
    expect(top.sub).toBe(specPostCountLabel(expected.viewsRead, expected.posts))

    const rows = readTableRows(section)
    expect(rows).toHaveLength(expected.posts)

    // This computer's rows are kept with local titles and local view counts.
    expect(findRowByTitle(section, 'Local Exact Same Link').textContent).toContain('5,000')
    expect(findRowByTitle(section, 'Local Shorts Form').textContent).toContain('7,200')
    expect(findRowByTitle(section, 'Local YoutuBe Shortlink').textContent).toContain('2,000')
    expect(findRowByTitle(section, 'Local Unique Reel').textContent).toContain('1,800')

    // Unique remote video is included.
    expect(findRowByTitle(section, 'Remote Unique TikTok').textContent).toContain('3,100')

    // Remote duplicates are excluded.
    expect(within(section).queryByText('Remote Duplicate Exact')).toBeNull()
    expect(within(section).queryByText('Remote Duplicate Watch Form')).toBeNull()
    expect(within(section).queryByText('Remote Duplicate Shorts Form')).toBeNull()
  })

  // 3. Every filter and every sort is over the whole merged set, also with > 200 local posts (Load more)
  it('3. UX412: every filter and every sort operates over the whole merged set across >200 local posts and remote posts', async () => {
    bridge.localAccounts = [
      makeLocalAccount('mac_a', 'youtube', 'maca'),
      makeLocalAccount('mac_b', 'instagram', 'macb')
    ]

    const baseTime = Date.parse('2026-12-27T12:00:00Z')
    const localRows: ViewsRow[] = []
    // 202 normal local posts with views 50,000 down to 9,800 (step 200) and possible likes <= views (1% to 3% ratio)
    for (let i = 0; i < 202; i++) {
      const id = i + 1
      const isA = i % 2 === 0
      const views = 50000 - i * 200
      const ratio = 0.01 + (i % 5) * 0.005
      const likes = Math.max(1, Math.floor(views * ratio))
      const eng = Number(((likes / views) * 100).toFixed(2))
      localRows.push(
        makeLocalRow({
          id,
          account: isA ? 'mac_a' : 'mac_b',
          handle: isA ? 'maca' : 'macb',
          platform: isA ? 'youtube' : 'instagram',
          title: `Local Clip ${id}`,
          posted_at: new Date(baseTime - i * 1800_000).toISOString(),
          views,
          likes,
          engagement_pct: eng,
          engagement_status: 'ok',
          earned_usd: Number((i % 15).toFixed(2)),
          paid_usd: Number((i % 15).toFixed(2)),
          market_status: 'approved'
        })
      )
    }

    // Two sentinel local posts with views below all 202 normal locals so they sit on page 2 under views sort,
    // with possible like counts (likes <= views).
    localRows.push(
      makeLocalRow({
        id: 203,
        account: 'mac_a',
        handle: 'maca',
        platform: 'youtube',
        title: 'Local Page2 Newest',
        posted_at: '2026-12-28T11:59:00Z',
        views: 500,
        likes: 10,
        engagement_pct: 2.0,
        engagement_status: 'ok',
        earned_usd: 1,
        paid_usd: 1,
        market_status: 'approved'
      }),
      makeLocalRow({
        id: 204,
        account: 'mac_b',
        handle: 'macb',
        platform: 'instagram',
        title: 'Local Page2 Top Earner',
        posted_at: '2026-12-20T01:00:00Z',
        views: 4000,
        likes: 3600,
        engagement_pct: 90.0,
        engagement_status: 'ok',
        earned_usd: 500,
        paid_usd: 500,
        market_status: 'approved'
      })
    )

    const remoteInputs: RemotePostInput[] = [
      {
        id: 8001,
        account: 'pc_a',
        handle: 'pca',
        platform: 'tiktok',
        title: 'Remote Top Views',
        url: 'https://www.tiktok.com/@pca/video/7400000000000008001',
        posted_at: '2026-12-28T11:58:00Z',
        views: 250000,
        paid_usd: 300,
        market_status: 'approved'
      },
      {
        id: 8002,
        account: 'pc_a',
        handle: 'pca',
        platform: 'tiktok',
        title: 'Remote Mid Views',
        url: 'https://www.tiktok.com/@pca/video/7400000000000008002',
        posted_at: '2026-12-24T12:00:00Z',
        views: 30150,
        paid_usd: 15,
        market_status: 'approved'
      },
      {
        id: 8003,
        account: 'pc_b',
        handle: 'pcb',
        platform: 'youtube',
        title: 'Remote Low Views',
        url: 'https://www.youtube.com/watch?v=remLow00003',
        posted_at: '2026-12-22T06:00:00Z',
        views: 4500,
        paid_usd: 0,
        warmup: true
      }
    ]

    bridge.localPosts = localRows
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      posts: remoteInputs.map(makeRemotePostRecord)
    })

    const expectedAll = specSum([
      ...localRows.map((r) => ({ views: r.views, earned_usd: r.earned_usd })),
      ...remoteInputs.map((r) => ({ views: r.views, earned_usd: r.paid_usd ?? 0 }))
    ])
    const expectedMacA = specSum(localRows.filter((r) => r.account === 'mac_a'))
    const expectedPcA = specSum(remoteInputs.filter((r) => r.account === 'pc_a'))

    const { user, section } = await openViewsScreen()

    // Grand totals reflect all 207 posts (both pages of local + all remote), not just first 200.
    const top = readTopViewsMetric(section)
    expect(top.value).toBe(fmtInt(expectedAll.views))
    expect(top.sub).toBe(specPostCountLabel(expectedAll.viewsRead, expectedAll.posts))

    // Default sort is Views: Remote Top Views (250,000) must be row 0.
    const firstRows = readTableRows(section)
    expect(firstRows[0]?.textContent).toContain('Remote Top Views')

    // Load all remaining pages if paged via Load more, and check global descending order.
    await clickLoadMoreUntilDone(user, section)
    const allViewsSortedRows = readTableRows(section)
    expect(allViewsSortedRows).toHaveLength(207)
    const renderedViews = allViewsSortedRows.map((tr) => {
      const txt = tr.querySelector('.vw-views-main')?.textContent?.trim() ?? ''
      return Number(txt.replace(/,/g, ''))
    })
    for (let i = 1; i < renderedViews.length; i++) {
      expect(renderedViews[i - 1]).toBeGreaterThanOrEqual(renderedViews[i])
    }
    // Remote Mid Views (30,150) is interleaved among local rows, not grouped per computer.
    const midIdx = allViewsSortedRows.findIndex((tr) => tr.textContent?.includes('Remote Mid Views'))
    expect(midIdx).toBeGreaterThan(50)
    expect(midIdx).toBeLessThan(150)
    // Remote Low Views (4,500) sits ahead of page-2 locals (4,000 and 500).
    const lowIdx = allViewsSortedRows.findIndex((tr) => tr.textContent?.includes('Remote Low Views'))
    const p2Idx = allViewsSortedRows.findIndex((tr) => tr.textContent?.includes('Local Page2 Newest'))
    expect(lowIdx).toBeGreaterThan(200)
    expect(lowIdx).toBeLessThan(p2Idx)

    const sortGroup = within(section).getByRole('group', { name: 'Sort posts' })

    // Sort by Newest: Local Page2 Newest first, Remote Top Views second.
    await user.click(within(sortGroup).getByRole('button', { name: 'Newest' }))
    await waitFor(() => {
      const r = readTableRows(section)
      expect(r[0]?.textContent).toContain('Local Page2 Newest')
      expect(r[1]?.textContent).toContain('Remote Top Views')
    })

    // Sort by Earnings: Local Page2 Top Earner ($500) first, Remote Top Views ($300) second.
    await user.click(within(sortGroup).getByRole('button', { name: 'Earnings' }))
    await waitFor(() => {
      const r = readTableRows(section)
      expect(r[0]?.textContent).toContain('Local Page2 Top Earner')
      expect(r[1]?.textContent).toContain('Remote Top Views')
    })

    // Sort by Likes: Local Page2 Top Earner (3,600 likes <= 4,000 views) first, full order monotonic across all 207 rows.
    await user.click(within(sortGroup).getByRole('button', { name: 'Likes' }))
    await clickLoadMoreUntilDone(user, section)
    await waitFor(() => {
      const r = readTableRows(section)
      expect(r).toHaveLength(207)
      expect(r[0]?.textContent).toContain('Local Page2 Top Earner')
      const parsedLikes = r.map((tr) => {
        const txt = tr.querySelector('.vw-likes')?.textContent?.trim() ?? '-'
        return txt === '-' ? null : Number(txt.replace(/,/g, ''))
      })
      let seenNull = false
      for (let i = 0; i < parsedLikes.length; i++) {
        const v = parsedLikes[i]
        if (v === null) {
          seenNull = true
        } else {
          expect(seenNull).toBe(false)
          if (i > 0 && parsedLikes[i - 1] !== null) {
            expect(parsedLikes[i - 1]!).toBeGreaterThanOrEqual(v)
          }
        }
      }
    })

    // Sort by Ratio (engagement): Local Page2 Top Earner (90%) first, full order monotonic across all 207 rows.
    await user.click(within(sortGroup).getByRole('button', { name: 'Ratio' }))
    await clickLoadMoreUntilDone(user, section)
    await waitFor(() => {
      const r = readTableRows(section)
      expect(r).toHaveLength(207)
      expect(r[0]?.textContent).toContain('Local Page2 Top Earner')
      const parsedRatios = r.map((tr) => {
        const txt = tr.querySelector('.vw-eng-main')?.textContent?.trim() ?? '-'
        const m = txt.match(/([0-9]+(?:\.[0-9]+)?)%/)
        return m ? Number(m[1]) : null
      })
      let seenNull = false
      for (let i = 0; i < parsedRatios.length; i++) {
        const v = parsedRatios[i]
        if (v === null) {
          seenNull = true
        } else {
          expect(seenNull).toBe(false)
          if (i > 0 && parsedRatios[i - 1] !== null) {
            expect(parsedRatios[i - 1]!).toBeGreaterThanOrEqual(v)
          }
        }
      }
    })

    // Sort by Account: group headers include both local and remote accounts with merged counts.
    await user.click(within(sortGroup).getByRole('button', { name: 'Account' }))
    await waitFor(() => {
      expect(within(section).queryByLabelText('Loading views')).toBeNull()
    })
    await clickLoadMoreUntilDone(user, section)
    await waitFor(() => {
      const groups = Array.from(section.querySelectorAll('tbody tr.vw-group-row')).map((g) => g.textContent ?? '')
      expect(groups.some((t) => t.includes(specAccountChipLabel('youtube', 'maca')) && t.includes('102 posts'))).toBe(true)
      expect(groups.some((t) => t.includes(specAccountChipLabel('instagram', 'macb')) && t.includes('102 posts'))).toBe(true)
      expect(groups.some((t) => t.includes(specAccountChipLabel('tiktok', 'pca')) && t.includes('2 posts'))).toBe(true)
      expect(groups.some((t) => t.includes(specAccountChipLabel('youtube', 'pcb')) && t.includes('1 post'))).toBe(true)
    })

    // Account filter: pick remote TikTok account pca (no @) -> only its 2 posts and exact sum.
    const chips = readAccountChips(section)
    const pcaChip = chips.find((c) => c.textContent?.includes(specAccountChipLabel('tiktok', 'pca')))
    expect(pcaChip).toBeTruthy()
    await user.click(pcaChip!)
    await waitFor(() => {
      const m = readTopViewsMetric(section)
      expect(m.value).toBe(fmtInt(expectedPcA.views))
      expect(m.sub).toBe(specPostCountLabel(expectedPcA.viewsRead, expectedPcA.posts))
      expect(readTableRows(section)).toHaveLength(2)
    })

    // Account filter: pick local YouTube account maca (no @) -> all 102 posts including Local Page2 Newest.
    const macaChip = readAccountChips(section).find((c) => c.textContent?.includes(specAccountChipLabel('youtube', 'maca')))
    expect(macaChip).toBeTruthy()
    await user.click(macaChip!)
    await waitFor(() => {
      const m = readTopViewsMetric(section)
      expect(m.value).toBe(fmtInt(expectedMacA.views))
      expect(m.sub).toBe(specPostCountLabel(expectedMacA.viewsRead, expectedMacA.posts))
    })

    // Return to All accounts -> full 207 merged totals restored.
    const allChip = readAccountChips(section).find((c) => c.textContent?.includes('All accounts'))
    await user.click(allChip!)
    await waitFor(() => {
      const m = readTopViewsMetric(section)
      expect(m.value).toBe(fmtInt(expectedAll.views))
      expect(m.sub).toBe(specPostCountLabel(expectedAll.viewsRead, expectedAll.posts))
    })
  })

  // 4. Other computer sends totals but no post list
  it('4. UX412: when other computer sends totals with no post list, All accounts includes totals once and says posts are not listed', async () => {
    bridge.localAccounts = [makeLocalAccount('mac_a', 'youtube', 'maca')]
    bridge.localPosts = [
      makeLocalRow({
        id: 21,
        account: 'mac_a',
        handle: 'maca',
        title: 'Mac Paid Clip',
        views: 1500,
        paid_usd: 2.5,
        earned_usd: 2.5,
        market_status: 'approved'
      }),
      makeLocalRow({
        id: 22,
        account: 'mac_a',
        handle: 'maca',
        title: 'Mac Warmup Clip',
        views: 500,
        warmup: true,
        earned_usd: 0
      })
    ]
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      accounts: [],
      posts: [],
      totals: {
        earnings: {
          views: 40000,
          views_with_warmups: 40000,
          posts: 10,
          tracked: 10,
          paid_usd: 12.25,
          est_usd: 0,
          last_tracked: new Date(Date.now() - 10 * 60_000).toISOString()
        },
        money: {
          approved_net_usd: 0,
          approved_posts: 0,
          approved_posts_read: 0,
          pending_net_usd: 0,
          pending_posts: 0,
          pending_posts_read: 0,
          synced_at: new Date(Date.now() - 10 * 60_000).toISOString()
        }
      }
    })

    const { user, section } = await openViewsScreen()

    // All accounts includes local (2,000 / 2 posts) + remote totals (40,000 / 10 posts) exactly once.
    const top = readTopViewsMetric(section)
    expect(top.value).toBe(fmtInt(42000))
    expect(top.sub).toBe(specPostCountLabel(12, 12))

    // Says the other computer's posts are not listed.
    expect(section.textContent ?? '').toMatch(/not listed|no post list|without.*posts/i)

    // Filtering to maca (YouTube, no @) shows only local posts (2,000 / 2 posts), and back to All accounts still adds once.
    const macaChip = readAccountChips(section).find((c) => c.textContent?.includes(specAccountChipLabel('youtube', 'maca')))
    expect(macaChip).toBeTruthy()
    await user.click(macaChip!)
    await waitFor(() => {
      const m = readTopViewsMetric(section)
      expect(m.value).toBe(fmtInt(2000))
      expect(m.sub).toBe('2 posts')
    })

    const allChip = readAccountChips(section).find((c) => c.textContent?.includes('All accounts'))
    await user.click(allChip!)
    await waitFor(() => {
      const m = readTopViewsMetric(section)
      expect(m.value).toBe(fmtInt(42000))
      expect(m.sub).toBe(specPostCountLabel(12, 12))
    })
  })

  // 5. No other computer, or never read: only this computer's posts (passes on current product)
  it('5. UX412: shows only this computer posts when no other computer is set up or when it has never been read', async () => {
    bridge.localAccounts = [makeLocalAccount('mac_only', 'youtube', 'maconly')]
    bridge.localPosts = [
      makeLocalRow({
        id: 31,
        account: 'mac_only',
        handle: 'maconly',
        title: 'Local Only Alpha',
        views: 3100,
        earned_usd: 5,
        paid_usd: 5,
        market_status: 'approved'
      }),
      makeLocalRow({
        id: 32,
        account: 'mac_only',
        handle: 'maconly',
        title: 'Local Only Beta',
        views: 900,
        earned_usd: 0,
        warmup: true
      })
    ]

    // Subcase A: no other computer configured
    bridge.remoteStatus = unconfiguredRemote()
    {
      const { section } = await openViewsScreen()
      const top = readTopViewsMetric(section)
      expect(top.value).toBe('4,000')
      expect(top.sub).toBe('2 posts')
      const rows = readTableRows(section)
      expect(rows).toHaveLength(2)
      expect(findRowByTitle(section, 'Local Only Alpha').textContent).toContain('3,100')
      expect(findRowByTitle(section, 'Local Only Beta').textContent).toContain('900')
      expect(readAccountChips(section).map((c) => c.textContent)).toHaveLength(2)
    }

    cleanup()
    localStorage.clear()

    // Subcase B: other computer configured but never read (no status_time, no fetched_at, no posts, no totals)
    bridge.remoteStatus = neverReadRemote('Studio PC')
    {
      const { section } = await openViewsScreen()
      const top = readTopViewsMetric(section)
      expect(top.value).toBe('4,000')
      expect(top.sub).toBe('2 posts')
      const rows = readTableRows(section)
      expect(rows).toHaveLength(2)
      expect(findRowByTitle(section, 'Local Only Alpha').textContent).toContain('3,100')
      expect(findRowByTitle(section, 'Local Only Beta').textContent).toContain('900')
    }
  })

  // 6. Refresh asks both computers in one click, remote rows keep their own read time, unreachable keeps last rows + one short line
  it('6. UX413: Refresh asks both computers in one click, keeps remote read time, and keeps last rows with older time and one short line when unreachable', async () => {
    const threeHoursAgo = new Date(Date.now() - 3 * 3600_000).toISOString()
    const twoHoursAgo = new Date(Date.now() - 2 * 3600_000).toISOString()
    const twentyMinAgo = new Date(Date.now() - 20 * 60_000).toISOString()

    bridge.localAccounts = [makeLocalAccount('mac_yt', 'youtube', 'macyt')]
    bridge.localPosts = [
      makeLocalRow({
        id: 61,
        account: 'mac_yt',
        handle: 'macyt',
        title: 'Local Mac Clip',
        views: 2000,
        views_at: twentyMinAgo,
        read_at: twentyMinAgo
      })
    ]

    let currentRemote = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: threeHoursAgo,
      fetchedAt: threeHoursAgo,
      ageMinutes: 180,
      stale: true,
      offline: false,
      posts: [
        makeRemotePostRecord({
          id: 601,
          account: 'pc_yt',
          handle: 'pcyt',
          platform: 'youtube',
          title: 'Remote Studio Clip',
          url: 'https://www.youtube.com/watch?v=remClip00601',
          views: 6400,
          views_at: threeHoursAgo
        })
      ]
    })
    bridge.remoteStatus = currentRemote

    const { user, section } = await openViewsScreen()

    // Initial remote row shows 3 h ago.
    const initialRemoteRow = findRowByTitle(section, 'Remote Studio Clip')
    expect(initialRemoteRow.textContent).toContain('6,400')
    expect(initialRemoteRow.textContent).toContain('3 h ago')

    let localRefreshCount = 0
    bridge.onViewsRefresh = async () => {
      localRefreshCount += 1
      const nowIso = new Date().toISOString()
      const newViews = 2000 + localRefreshCount * 500
      bridge.localPosts = [
        makeLocalRow({
          id: 61,
          account: 'mac_yt',
          handle: 'macyt',
          title: 'Local Mac Clip',
          views: newViews,
          views_at: nowIso,
          read_at: nowIso
        })
      ]
      // Real bot starts running: true, then completes on views-refresh-status poll.
      const finished: ViewsRefreshState = {
        ...idleRefreshState(),
        run_id: `run-${localRefreshCount}`,
        running: false,
        started_at: nowIso,
        updated_at: nowIso,
        finished_at: nowIso,
        total: 1,
        checked: 1,
        updated: 1,
        results: {
          '61': {
            status: 'ok',
            views: newViews,
            views_at: nowIso,
            read_at: nowIso,
            prev_views: newViews - 500,
            views_delta: 500,
            likes: null,
            offline: false,
            error: null
          }
        }
      }
      bridge.refreshState = finished
      return {
        ok: true,
        started: true,
        already_running: false,
        ...finished,
        running: true,
        finished_at: null,
        checked: 0,
        updated: 0,
        results: {}
      }
    }

    let remoteRefreshCount = 0
    bridge.onOtherComputerStatus = async (isRefresh: boolean) => {
      if (!isRefresh) return currentRemote
      remoteRefreshCount += 1
      if (remoteRefreshCount === 1) {
        // First refresh: reachable, returns a newer remote reading from 2 h ago (still NOT "just now")
        currentRemote = makeRemoteStatus({
          computer: 'Studio PC',
          statusTime: twoHoursAgo,
          fetchedAt: new Date().toISOString(),
          ageMinutes: 120,
          stale: true,
          offline: false,
          refreshed: true,
          posts: [
            makeRemotePostRecord({
              id: 601,
              account: 'pc_yt',
              handle: 'pcyt',
              platform: 'youtube',
              title: 'Remote Studio Clip',
              url: 'https://www.youtube.com/watch?v=remClip00601',
              views: 6500,
              views_at: twoHoursAgo
            })
          ]
        })
        return currentRemote
      }
      // Second refresh: unreachable, keeps last cached row with its 2 h ago read time
      currentRemote = makeRemoteStatus({
        computer: 'Studio PC',
        statusTime: twoHoursAgo,
        fetchedAt: twoHoursAgo,
        ageMinutes: 120,
        stale: true,
        offline: true,
        refreshed: false,
        refreshError: 'Could not reach Studio PC.',
        posts: [
          makeRemotePostRecord({
            id: 601,
            account: 'pc_yt',
            handle: 'pcyt',
            platform: 'youtube',
            title: 'Remote Studio Clip',
            url: 'https://www.youtube.com/watch?v=remClip00601',
            views: 6500,
            views_at: twoHoursAgo
          })
        ]
      })
      return currentRemote
    }

    // Click Refresh once: must ask BOTH local bot (views-refresh) and other computer (other-computer-status --refresh).
    bridge.botCalls.length = 0
    const refreshBtn = within(section).getByRole('button', { name: /refresh/i })
    await user.click(refreshBtn)

    await waitFor(() => {
      const askedLocal = bridge.botCalls.some((c) => c.verb === 'views-refresh')
      const askedRemote = bridge.botCalls.some(
        (c) => c.verb === 'other-computer-status' && c.args.includes('--refresh')
      )
      expect(askedLocal).toBe(true)
      expect(askedRemote).toBe(true)
    })

    // Remote row updates to 6,500 and keeps its own read time ("2 h ago"), NEVER stamped with "just now".
    await waitFor(() => {
      const rRow = findRowByTitle(section, 'Remote Studio Clip')
      expect(rRow.textContent).toContain('6,500')
      expect(rRow.textContent).toContain('2 h ago')
      expect(rRow.textContent).not.toContain('just now')
    })

    // Wait until the first refresh finishes and Refresh is usable again before the second click.
    await waitFor(
      () => {
        const btn = within(section).getByRole('button', { name: /^refresh$/i })
        expect((btn as HTMLButtonElement).disabled).toBe(false)
        expect(btn.getAttribute('aria-busy')).toBe('false')
      },
      { timeout: 3000 }
    )
    expect(findRowByTitle(section, 'Local Mac Clip').textContent).toContain('2,500')

    // Click Refresh a second time while other computer is unreachable.
    bridge.botCalls.length = 0
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))

    await waitFor(() => {
      expect(
        bridge.botCalls.some((c) => c.verb === 'other-computer-status' && c.args.includes('--refresh'))
      ).toBe(true)
    })

    // Remote row stays visible with its older read time ("2 h ago"), not wiped and not stamped "just now".
    await waitFor(() => {
      const rRow = findRowByTitle(section, 'Remote Studio Clip')
      expect(rRow.textContent).toContain('6,500')
      expect(rRow.textContent).toContain('2 h ago')
      expect(rRow.textContent).not.toContain('just now')

      // One short line tells the user the other computer could not be reached.
      const noticeCandidates = Array.from(
        section.querySelectorAll('[role="status"], [role="alert"], .vw-banner, p, span, div')
      ).filter((el) => {
        if (el.children.length > 2) return false
        const t = el.textContent?.trim() ?? ''
        return t.length > 0 && t.length <= 160 && /offline|could not reach|unreachable|saved copy/i.test(t)
      })
      expect(noticeCandidates.length).toBeGreaterThanOrEqual(1)
    })
  })

  // 7. Null view count is shown as unknown, not 0, and does not change a sum
  it('7. UX412: null view counts render as unknown, never 0, and do not change totals or account sums', async () => {
    bridge.localAccounts = [makeLocalAccount('mac_a', 'youtube', 'maca')]
    bridge.localPosts = [
      makeLocalRow({
        id: 71,
        account: 'mac_a',
        handle: 'maca',
        title: 'Local Known Views',
        views: 1200
      }),
      makeLocalRow({
        id: 72,
        account: 'mac_a',
        handle: 'maca',
        title: 'Local Null Views',
        views: null,
        views_at: null,
        read_at: null
      })
    ]
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      posts: [
        makeRemotePostRecord({
          id: 701,
          account: 'pc_a',
          handle: 'pca',
          platform: 'tiktok',
          title: 'Remote Known Views',
          url: 'https://www.tiktok.com/@pca/video/7400000000000000701',
          views: 3800
        }),
        makeRemotePostRecord({
          id: 702,
          account: 'pc_a',
          handle: 'pca',
          platform: 'tiktok',
          title: 'Remote Null Views',
          url: 'https://www.tiktok.com/@pca/video/7400000000000000702',
          views: null,
          views_at: null
        }),
        makeRemotePostRecord({
          id: 703,
          account: 'pc_null',
          handle: 'pcnull',
          platform: 'instagram',
          title: 'Remote Only Null Account Clip',
          url: 'https://www.instagram.com/reel/remNull00703/',
          views: null,
          views_at: null
        })
      ]
    })

    const { section } = await openViewsScreen()

    // Sum ignores nulls: 1,200 + 3,800 = 5,000 across 2 of 5 posts read.
    const top = readTopViewsMetric(section)
    expect(top.value).toBe('5,000')
    expect(top.sub).toBe('2 of 5 posts read')

    // Every null-view row (local and remote) displays unknown (- or Unknown), never "0".
    for (const title of ['Local Null Views', 'Remote Null Views', 'Remote Only Null Account Clip']) {
      const tr = findRowByTitle(section, title)
      const viewsMain = tr.querySelector('.vw-views-main')?.textContent?.trim() ?? ''
      expect(viewsMain).not.toBe('0')
      expect(viewsMain).toMatch(/^(-|\u2014|unknown)$/i)
    }

    // Account chip sums ignore null rows too: maca (YouTube) = 1,200; pca (TikTok) = 3,800.
    const chips = readAccountChips(section)
    const macaChip = chips.find((c) => c.textContent?.includes(specAccountChipLabel('youtube', 'maca')))
    const pcaChip = chips.find((c) => c.textContent?.includes(specAccountChipLabel('tiktok', 'pca')))
    expect(macaChip).toBeTruthy()
    expect(pcaChip).toBeTruthy()
    expect(macaChip?.textContent).toContain('1,200')
    expect(pcaChip?.textContent).toContain('3,800')
  })

  // 8. Quick account changes show the last chosen account's rows and totals (and discard late older answers if any)
  it('8. UX412: quick account chip changes always show the last chosen account rows and totals', async () => {
    bridge.localAccounts = [
      makeLocalAccount('mac_slow', 'youtube', 'macslow'),
      makeLocalAccount('mac_fast', 'instagram', 'macfast')
    ]
    bridge.localPosts = [
      makeLocalRow({
        id: 81,
        account: 'mac_slow',
        handle: 'macslow',
        platform: 'youtube',
        title: 'Slow Account Clip',
        views: 1111
      }),
      makeLocalRow({
        id: 82,
        account: 'mac_fast',
        handle: 'macfast',
        platform: 'instagram',
        title: 'Fast Account Clip',
        views: 2222
      })
    ]
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      posts: [
        makeRemotePostRecord({
          id: 803,
          account: 'pc_third',
          handle: 'pcthird',
          platform: 'tiktok',
          title: 'Third Account Clip',
          url: 'https://www.tiktok.com/@pcthird/video/7400000000000000803',
          views: 3333
        })
      ]
    })

    const { user, section } = await openViewsScreen()
    expect(findRowByTitle(section, 'Slow Account Clip')).toBeTruthy()
    expect(findRowByTitle(section, 'Fast Account Clip')).toBeTruthy()
    expect(findRowByTitle(section, 'Third Account Clip')).toBeTruthy()

    // If the implementation issues per-account views-list calls, hold the older slow reply and resolve it late.
    const slowGate = deferred<ViewsListResponse>()
    let slowReply: ViewsListResponse | null = null
    bridge.onViewsList = (query, defaultReply) => {
      if (query.account === 'mac_slow') {
        slowReply = defaultReply()
        return slowGate.promise
      }
      return defaultReply()
    }

    const slowChip = readAccountChips(section).find((c) => c.textContent?.includes(specAccountChipLabel('youtube', 'macslow')))
    const thirdChip = readAccountChips(section).find((c) => c.textContent?.includes(specAccountChipLabel('tiktok', 'pcthird')))
    const fastChip = readAccountChips(section).find((c) => c.textContent?.includes(specAccountChipLabel('instagram', 'macfast')))
    expect(slowChip).toBeTruthy()
    expect(thirdChip).toBeTruthy()
    expect(fastChip).toBeTruthy()

    // Rapidly switch across accounts: YouTube -> TikTok -> Instagram.
    await user.click(slowChip!)
    await user.click(thirdChip!)
    await user.click(fastChip!)

    if (slowReply) {
      await act(async () => {
        slowGate.resolve(slowReply!)
        await new Promise((r) => setTimeout(r, 30))
      })
    }

    // Screen MUST show only the last chosen account (@macfast), with its exact row and totals.
    await waitFor(() => {
      expect(within(section).getByText('Fast Account Clip')).toBeTruthy()
      expect(within(section).queryByText('Slow Account Clip')).toBeNull()
      expect(within(section).queryByText('Third Account Clip')).toBeNull()
      const top = readTopViewsMetric(section)
      expect(top.value).toBe('2,222')
      expect(top.sub).toBe('1 post')
      expect(
        readAccountChips(section)
          .find((c) => c.textContent?.includes(specAccountChipLabel('instagram', 'macfast')))
          ?.getAttribute('aria-pressed')
      ).toBe('true')
    })

    // Rapidly switch again to remote account pcthird and confirm its rows and totals win.
    await user.click(slowChip!)
    await user.click(thirdChip!)
    await waitFor(() => {
      expect(within(section).getByText('Third Account Clip')).toBeTruthy()
      expect(within(section).queryByText('Slow Account Clip')).toBeNull()
      expect(within(section).queryByText('Fast Account Clip')).toBeNull()
      const top = readTopViewsMetric(section)
      expect(top.value).toBe('3,333')
      expect(top.sub).toBe('1 post')
      expect(
        readAccountChips(section)
          .find((c) => c.textContent?.includes(specAccountChipLabel('tiktok', 'pcthird')))
          ?.getAttribute('aria-pressed')
      ).toBe('true')
    })
  })

  // 9. Property test named with UX412 (fast-check, fixed seed, 25 cases)
  it('9. UX412 property: merged totals, post counts, deduplication, nulls, and account chips match spec over random local and remote post sets', async () => {
    const platArb = fc.constantFrom<'youtube' | 'instagram' | 'tiktok'>('youtube', 'instagram', 'tiktok')
    const viewsArb = fc.oneof(
      { weight: 2, arbitrary: fc.constant<number | null>(null) },
      { weight: 5, arbitrary: fc.integer({ min: 0, max: 40000 }) }
    )
    const videoCodeArb = fc.stringMatching(/^[A-Za-z0-9]{11}$/)

    const localSpecArb = fc.record({
      acctIdx: fc.integer({ min: 0, max: 1 }),
      videoCode: videoCodeArb,
      ytForm: fc.constantFrom<'watch' | 'shorts' | 'youtu'>('watch', 'shorts', 'youtu'),
      views: viewsArb
    })

    const remoteSpecArb = fc.record({
      acctIdx: fc.integer({ min: 0, max: 1 }),
      videoCode: videoCodeArb,
      ytForm: fc.constantFrom<'watch' | 'shorts' | 'youtu'>('watch', 'shorts', 'youtu'),
      views: viewsArb,
      overlapLocalIdx: fc.option(fc.integer({ min: 0, max: 4 }), { nil: null })
    })

    const formatUrl = (
      platform: 'youtube' | 'instagram' | 'tiktok',
      code: string,
      ytForm: 'watch' | 'shorts' | 'youtu',
      handle: string,
      numFallback: number
    ): string => {
      if (platform === 'youtube') {
        if (ytForm === 'shorts') return `https://www.youtube.com/shorts/${code}`
        if (ytForm === 'youtu') return `https://youtu.be/${code}`
        return `https://www.youtube.com/watch?v=${code}`
      }
      if (platform === 'instagram') return `https://www.instagram.com/reel/${code}/`
      return `https://www.tiktok.com/@${handle}/video/7400000000000${String(numFallback).padStart(6, '0')}`
    }

    await fc.assert(
      fc.asyncProperty(
        fc.tuple(platArb, platArb, platArb, platArb),
        fc.array(localSpecArb, { minLength: 0, maxLength: 4 }),
        fc.array(remoteSpecArb, { minLength: 0, maxLength: 4 }),
        async (acctPlatforms, localSpecs, remoteSpecs) => {
          cleanup()
          localStorage.clear()

          const localPlats = [acctPlatforms[0], acctPlatforms[1]]
          const remotePlats = [acctPlatforms[2], acctPlatforms[3]]

          // Ensure unique local video keys so L itself has distinct videos
          const usedLocalKeys = new Set<string>()
          const localRows: ViewsRow[] = []
          const localAcctMap = new Map<string, Account>()

          localSpecs.forEach((s, i) => {
            const id = i + 1
            const acctId = `mac_${s.acctIdx}`
            const handle = `mac${s.acctIdx}`
            const platform = localPlats[s.acctIdx]
            const url = formatUrl(platform, `${s.videoCode}${i}`, s.ytForm, handle, 100 + i)
            const k = specKey({ platform, url, id })
            if (usedLocalKeys.has(k)) return
            usedLocalKeys.add(k)
            if (!localAcctMap.has(acctId)) {
              localAcctMap.set(acctId, makeLocalAccount(acctId, platform, handle))
            }
            localRows.push(
              makeLocalRow({
                id,
                account: acctId,
                handle,
                platform,
                title: `Loc_${id}`,
                url,
                views: s.views,
                views_at: s.views === null ? null : new Date(Date.now() - (i + 1) * 60_000).toISOString(),
                read_at: s.views === null ? null : new Date(Date.now() - (i + 1) * 60_000).toISOString()
              })
            )
          })

          // Build remote posts, deliberately injecting overlaps (including YouTube link variations)
          const usedRemoteKeys = new Set<string>()
          const remoteInputs: RemotePostInput[] = []
          remoteSpecs.forEach((s, i) => {
            const id = 5000 + i
            let acctId = `pc_${s.acctIdx}`
            let handle = `pc${s.acctIdx}`
            let platform = remotePlats[s.acctIdx]
            let url: string
            if (s.overlapLocalIdx !== null && localRows.length > 0) {
              const target = localRows[s.overlapLocalIdx % localRows.length]
              platform = target.platform as 'youtube' | 'instagram' | 'tiktok'
              acctId = `pc_dup_${platform}`
              handle = `pcdup${platform}`
              if (platform === 'youtube') {
                const vid = specExtractVideoId('youtube', target.url)!
                // Flip YouTube link form to exercise cross-form deduplication
                const altForm = s.ytForm === 'watch' ? 'shorts' : s.ytForm === 'shorts' ? 'youtu' : 'watch'
                url = formatUrl('youtube', vid, altForm, handle, 5000 + i)
              } else {
                url = target.url
              }
            } else {
              url = formatUrl(platform, `r${s.videoCode}${i}`, s.ytForm, handle, 5000 + i)
            }
            const k = specKey({ platform, url, id })
            if (usedRemoteKeys.has(k)) return
            usedRemoteKeys.add(k)
            remoteInputs.push({
              id,
              account: acctId,
              handle,
              platform,
              title: `Rem_${id}`,
              url,
              views: s.views,
              views_at: s.views === null ? null : new Date(Date.now() - (i + 10) * 60_000).toISOString()
            })
          })

          bridge.localAccounts = [...localAcctMap.values()]
          bridge.localPosts = localRows
          bridge.remoteStatus = makeRemoteStatus({
            computer: 'Studio PC',
            posts: remoteInputs.map(makeRemotePostRecord)
          })
          bridge.onViewsList = undefined
          bridge.onViewsRefresh = undefined
          bridge.onOtherComputerStatus = undefined

          // Independent spec oracle over L and O
          const merged = specMerge(
            localRows.map((r) => ({
              id: r.id,
              account: r.account,
              handle: r.handle,
              platform: r.platform,
              title: r.title,
              url: r.url,
              views: r.views
            })),
            remoteInputs.map((r) => ({
              id: r.id,
              account: r.account,
              handle: r.handle,
              platform: r.platform,
              title: r.title,
              url: r.url,
              views: r.views
            }))
          )
          const expected = specSum(merged)

          const { section } = await openViewsScreen()

          // Verify grand totals on screen match spec oracle:
          // "Unknown" when posts exist with 0 known views; "0" only for empty set or known views summing to 0.
          const top = readTopViewsMetric(section)
          expect(top.value).toBe(specMetricViewsLabel(expected.posts, expected.viewsRead, expected.views))
          expect(top.sub).toBe(specPostCountLabel(expected.viewsRead, expected.posts))

          const renderedRows = readTableRows(section)
          expect(renderedRows).toHaveLength(expected.posts)

          if (expected.posts === 0) {
            expect(within(section).getByText(/no posts online yet/i)).toBeTruthy()
          } else {
            // No null-view row ever displays "0"
            for (const row of merged) {
              const tr = findRowByTitle(section, row.title)
              const vMain = tr.querySelector('.vw-views-main')?.textContent?.trim() ?? ''
              if (row.views === null) {
                expect(vMain).not.toBe('0')
              } else {
                expect(vMain).toBe(fmtInt(row.views))
              }
            }

            // Every account with at least one row in R has a chip with its exact label and view sum
            const byAcct = new Map<string, { label: string; posts: number; viewsRead: number; views: number }>()
            for (const r of merged) {
              const cur = byAcct.get(r.account) ?? {
                label: specAccountChipLabel(r.platform, r.handle),
                posts: 0,
                viewsRead: 0,
                views: 0
              }
              cur.posts += 1
              if (r.views !== null) {
                cur.viewsRead += 1
                cur.views += r.views
              }
              byAcct.set(r.account, cur)
            }
            const chips = readAccountChips(section)
            for (const { label, posts, viewsRead, views } of byAcct.values()) {
              const chip = chips.find((c) => c.textContent?.includes(label))
              expect(chip, `Missing chip for ${label}`).toBeTruthy()
              expect(chip?.textContent).toContain(specMetricViewsLabel(posts, viewsRead, views))
            }
          }
        }
      ),
      { seed: 20261228, numRuns: 25 }
    )
  }, 30_000)

  // 10. UX413 Read ... ago line across remote-only, local-older, local-newer, single-account filter, and no reading time
  it('10. UX413: Read-age line shows newest reading time among shown posts across computers, per account, and Not read yet when none', async () => {
    const minsAgo = (m: number) => new Date(Date.now() - (m * 60_000 + 30_000)).toISOString()

    // Case A: posts only on the other computer
    const remOlder = minsAgo(4 * 60 + 20)
    const remNewer = minsAgo(25)
    bridge.localAccounts = []
    bridge.localPosts = []
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: remNewer,
      fetchedAt: remNewer,
      posts: [
        makeRemotePostRecord({
          id: 1001,
          account: 'pc_a',
          handle: 'pca',
          platform: 'youtube',
          title: 'Remote Older Clip',
          url: 'https://www.youtube.com/watch?v=ageRem01001',
          views: 3000,
          views_at: remOlder
        }),
        makeRemotePostRecord({
          id: 1002,
          account: 'pc_b',
          handle: 'pcb',
          platform: 'tiktok',
          title: 'Remote Newer Clip',
          url: 'https://www.tiktok.com/@pcb/video/7400000000000001002',
          views: 5000,
          views_at: remNewer
        })
      ]
    })
    {
      const { section } = await openViewsScreen()
      const earned = readTopEarnedMetric(section)
      expect(earned.sub).toBe(specReadAgeLine([remOlder, remNewer], Date.now()))
      expect(earned.sub).toBe('Read 25 min ago')
    }

    cleanup()
    localStorage.clear()

    // Case B: both computers with this computer older
    const localOlder = minsAgo(6 * 60 + 20)
    const remoteFresher = minsAgo(18)
    bridge.localAccounts = [makeLocalAccount('mac_yt', 'youtube', 'macyt')]
    bridge.localPosts = [
      makeLocalRow({
        id: 1011,
        account: 'mac_yt',
        handle: 'macyt',
        platform: 'youtube',
        title: 'Local Older Reading',
        views: 1400,
        views_at: localOlder,
        read_at: localOlder
      })
    ]
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: remoteFresher,
      fetchedAt: remoteFresher,
      posts: [
        makeRemotePostRecord({
          id: 1012,
          account: 'pc_yt',
          handle: 'pcyt',
          platform: 'youtube',
          title: 'Remote Fresher Reading',
          url: 'https://www.youtube.com/watch?v=ageRem01012',
          views: 2600,
          views_at: remoteFresher
        })
      ]
    })
    {
      const { section } = await openViewsScreen()
      const earned = readTopEarnedMetric(section)
      expect(earned.sub).toBe(specReadAgeLine([localOlder, remoteFresher], Date.now()))
      expect(earned.sub).toBe('Read 18 min ago')
    }

    cleanup()
    localStorage.clear()

    // Case C & D: both computers with this computer newer + single-account filter follows chosen account
    const localFresher = minsAgo(7)
    const remoteStaler = minsAgo(5 * 60 + 20)
    bridge.localAccounts = [makeLocalAccount('mac_yt', 'youtube', 'macyt')]
    bridge.localPosts = [
      makeLocalRow({
        id: 1021,
        account: 'mac_yt',
        handle: 'macyt',
        platform: 'youtube',
        title: 'Local Newer Reading',
        views: 2100,
        views_at: localFresher,
        read_at: localFresher
      })
    ]
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: remoteStaler,
      fetchedAt: remoteStaler,
      posts: [
        makeRemotePostRecord({
          id: 1022,
          account: 'pc_yt',
          handle: 'pcyt',
          platform: 'youtube',
          title: 'Remote Staler Reading',
          url: 'https://www.youtube.com/watch?v=ageRem01022',
          views: 4200,
          views_at: remoteStaler
        }),
        makeRemotePostRecord({
          id: 1023,
          account: 'pc_unread',
          handle: 'pcunread',
          platform: 'instagram',
          title: 'Remote Never Read Clip',
          url: 'https://www.instagram.com/reel/ageUnr01023/',
          views: null,
          views_at: null
        })
      ]
    })
    {
      const { user, section } = await openViewsScreen()
      // All accounts -> newest is local (7 min ago)
      expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([localFresher, remoteStaler, null], Date.now()))
      expect(readTopEarnedMetric(section).sub).toBe('Read 7 min ago')

      // Pick remote account pcyt -> follows pcyt's reading time (5 h ago)
      const pcytChip = readAccountChips(section).find((c) => c.textContent?.includes(specAccountChipLabel('youtube', 'pcyt')))
      expect(pcytChip).toBeTruthy()
      await user.click(pcytChip!)
      await waitFor(() => {
        expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([remoteStaler], Date.now()))
        expect(readTopEarnedMetric(section).sub).toBe('Read 5 h ago')
      })

      // Pick Instagram account @pcunread (no reading time) -> Not read yet
      const unreadChip = readAccountChips(section).find((c) => c.textContent?.includes(specAccountChipLabel('instagram', 'pcunread')))
      expect(unreadChip).toBeTruthy()
      await user.click(unreadChip!)
      await waitFor(() => {
        expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([null], Date.now()))
        expect(readTopEarnedMetric(section).sub).toBe('Not read yet')
      })

      // Pick local account macyt -> follows macyt's reading time (7 min ago)
      const macytChip = readAccountChips(section).find((c) => c.textContent?.includes(specAccountChipLabel('youtube', 'macyt')))
      expect(macytChip).toBeTruthy()
      await user.click(macytChip!)
      await waitFor(() => {
        expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([localFresher], Date.now()))
        expect(readTopEarnedMetric(section).sub).toBe('Read 7 min ago')
      })
    }

    cleanup()
    localStorage.clear()

    // Case E: no reading time at all on any shown post (both computers have unread posts)
    bridge.localAccounts = [makeLocalAccount('mac_u', 'youtube', 'macu')]
    bridge.localPosts = [
      makeLocalRow({
        id: 1031,
        account: 'mac_u',
        handle: 'macu',
        platform: 'youtube',
        title: 'Local Unread Clip',
        views: null,
        views_at: null,
        read_at: null
      })
    ]
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: null,
      fetchedAt: null,
      ageMinutes: null,
      posts: [
        makeRemotePostRecord({
          id: 1032,
          account: 'pc_u',
          handle: 'pcu',
          platform: 'tiktok',
          title: 'Remote Unread Clip',
          url: 'https://www.tiktok.com/@pcu/video/7400000000000001032',
          views: null,
          views_at: null
        })
      ]
    })
    {
      const { section } = await openViewsScreen()
      expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([null, null], Date.now()))
      expect(readTopEarnedMetric(section).sub).toBe('Not read yet')
      expect(readAccountChips(section).find((c) => c.textContent?.includes('All accounts'))?.textContent).toContain(
        'Unknown (2)'
      )
    }
  })

  // 11. UX413 Read-age line before and after a Refresh where this computer read nothing new
  it('11. UX413: Read-age line before and after Refresh where this computer reads nothing new never stamps this computer time', async () => {
    const minsAgo = (m: number) => new Date(Date.now() - (m * 60_000 + 30_000)).toISOString()

    // Subcase A: local has older post (8 h ago), remote has newer post (2 h ago); Refresh reads nothing new on local
    const eightHoursAgo = minsAgo(8 * 60 + 20)
    const twoHoursAgo = minsAgo(2 * 60 + 20)
    bridge.localAccounts = [makeLocalAccount('mac_yt', 'youtube', 'macyt')]
    bridge.localPosts = [
      makeLocalRow({
        id: 1101,
        account: 'mac_yt',
        handle: 'macyt',
        platform: 'youtube',
        title: 'Local Stale Clip',
        views: 1000,
        views_at: eightHoursAgo,
        read_at: eightHoursAgo
      })
    ]
    const unchangedRemote = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: twoHoursAgo,
      fetchedAt: twoHoursAgo,
      ageMinutes: 140,
      stale: true,
      posts: [
        makeRemotePostRecord({
          id: 1102,
          account: 'pc_yt',
          handle: 'pcyt',
          platform: 'youtube',
          title: 'Remote Unchanged Clip',
          url: 'https://www.youtube.com/watch?v=ageRef01102',
          views: 4000,
          views_at: twoHoursAgo
        })
      ]
    })
    bridge.remoteStatus = unchangedRemote

    {
      const { user, section } = await openViewsScreen()
      const expectedBefore = specReadAgeLine([eightHoursAgo, twoHoursAgo], Date.now())
      expect(expectedBefore).toBe('Read 2 h ago')
      expect(readTopEarnedMetric(section).sub).toBe(expectedBefore)

      // Refresh runs on both computers, but local updates 0 posts and remote returns the same 2 h ago reading.
      const nowIso = new Date().toISOString()
      bridge.onViewsRefresh = async () => {
        bridge.refreshState = {
          ...idleRefreshState(),
          run_id: 'noop-1',
          running: false,
          started_at: nowIso,
          updated_at: nowIso,
          finished_at: nowIso,
          total: 1,
          checked: 1,
          updated: 0,
          skipped_fresh: 1,
          results: {}
        }
        return { ok: true, started: true, already_running: false, ...bridge.refreshState }
      }
      bridge.onOtherComputerStatus = async () => unchangedRemote

      await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
      await waitFor(() => {
        const btn = within(section).getByRole('button', { name: /^refresh$/i })
        expect((btn as HTMLButtonElement).disabled).toBe(false)
        expect(btn.getAttribute('aria-busy')).toBe('false')
      })

      // Still "Read 2 h ago", never stamped with "Read just now"!
      expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([eightHoursAgo, twoHoursAgo], Date.now()))
      expect(readTopEarnedMetric(section).sub).toBe('Read 2 h ago')
      expect(readTopEarnedMetric(section).sub).not.toBe('Read just now')
    }

    cleanup()
    localStorage.clear()

    // Subcase B: local has 0 posts, remote starts at 3 h ago; Refresh reads nothing on local and remote brings a 42 min ago reading
    const threeHoursAgo = minsAgo(3 * 60 + 20)
    const fortyTwoMinAgo = minsAgo(42)
    bridge.localAccounts = []
    bridge.localPosts = []
    bridge.onViewsRefresh = undefined
    bridge.onOtherComputerStatus = undefined
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: threeHoursAgo,
      fetchedAt: threeHoursAgo,
      ageMinutes: 200,
      stale: true,
      posts: [
        makeRemotePostRecord({
          id: 1111,
          account: 'pc_yt',
          handle: 'pcyt',
          platform: 'youtube',
          title: 'Remote Only Refresh Clip',
          url: 'https://www.youtube.com/watch?v=ageRef01111',
          views: 6000,
          views_at: threeHoursAgo
        })
      ]
    })

    {
      const { user, section } = await openViewsScreen()
      expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([threeHoursAgo], Date.now()))
      expect(readTopEarnedMetric(section).sub).toBe('Read 3 h ago')

      const nowIso = new Date().toISOString()
      bridge.onViewsRefresh = async () => {
        bridge.refreshState = {
          ...idleRefreshState(),
          run_id: 'noop-2',
          running: false,
          started_at: nowIso,
          updated_at: nowIso,
          finished_at: nowIso,
          total: 0,
          checked: 0,
          updated: 0,
          results: {}
        }
        return { ok: true, started: true, already_running: false, ...bridge.refreshState }
      }
      bridge.onOtherComputerStatus = async () =>
        makeRemoteStatus({
          computer: 'Studio PC',
          statusTime: fortyTwoMinAgo,
          fetchedAt: nowIso,
          ageMinutes: 42,
          stale: true,
          refreshed: true,
          posts: [
            makeRemotePostRecord({
              id: 1111,
              account: 'pc_yt',
              handle: 'pcyt',
              platform: 'youtube',
              title: 'Remote Only Refresh Clip',
              url: 'https://www.youtube.com/watch?v=ageRef01111',
              views: 6300,
              views_at: fortyTwoMinAgo
            })
          ]
        })

      await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
      await waitFor(() => {
        expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([fortyTwoMinAgo], Date.now()))
        expect(readTopEarnedMetric(section).sub).toBe('Read 42 min ago')
      })
      expect(readTopEarnedMetric(section).sub).not.toBe('Read just now')
    }
  })

  // 12. Full audit of the Views screen head: Earned card, unknown Earned, chip earnings & tooltips,
  //     All accounts chip invariance, unlisted Earned/Read/banner toggle, Sort bar labels, and Refresh button state.
  it('12. UX412/UX413 head audit: Earned totals, chip earnings and tooltips, All accounts chip, unlisted head, Sort bar, and Refresh button state', async () => {
    const minsAgo = (m: number) => new Date(Date.now() - (m * 60_000 + 30_000)).toISOString()

    // Part A: Mixed local + remote accounts with paid, $0 warmup, and unknown-earnings posts
    const tLocalPaid = minsAgo(90)
    const tRemotePaid = minsAgo(32)
    bridge.localAccounts = [
      makeLocalAccount('mac_paid', 'youtube', 'macyt'),
      makeLocalAccount('mac_zero', 'instagram', 'maczero')
    ]
    bridge.localPosts = [
      makeLocalRow({
        id: 1201,
        account: 'mac_paid',
        handle: 'macyt',
        platform: 'youtube',
        title: 'Mac Settled Clip',
        views: 10000,
        views_at: tLocalPaid,
        read_at: tLocalPaid,
        paid_usd: 12.5,
        earned_usd: 12.5,
        market_status: 'approved'
      }),
      makeLocalRow({
        id: 1202,
        account: 'mac_zero',
        handle: 'maczero',
        platform: 'instagram',
        title: 'Mac Warmup Clip',
        views: 1500,
        views_at: tLocalPaid,
        read_at: tLocalPaid,
        warmup: true,
        earned_usd: 0
      })
    ]
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: tRemotePaid,
      fetchedAt: tRemotePaid,
      posts: [
        makeRemotePostRecord({
          id: 1203,
          account: 'pc_paid',
          handle: 'pctt',
          platform: 'tiktok',
          title: 'PC Settled Clip A',
          url: 'https://www.tiktok.com/@pctt/video/7400000000000001203',
          views: 8000,
          views_at: tRemotePaid,
          paid_usd: 7.25,
          market_status: 'approved'
        }),
        makeRemotePostRecord({
          id: 1204,
          account: 'pc_paid',
          handle: 'pctt',
          platform: 'tiktok',
          title: 'PC Settled Clip B',
          url: 'https://www.tiktok.com/@pctt/video/7400000000000001204',
          views: 2000,
          views_at: tRemotePaid,
          paid_usd: 3.1,
          market_status: 'approved'
        }),
        makeRemotePostRecord({
          id: 1205,
          account: 'pc_unk',
          handle: 'pcunk',
          platform: 'youtube',
          title: 'PC Unknown Earnings Clip',
          url: 'https://www.youtube.com/watch?v=headUnk1205',
          views: null,
          views_at: null,
          need: null,
          paid_usd: null
        })
      ]
    })

    const expectedTotalViews = 10000 + 1500 + 8000 + 2000
    const expectedTotalEarned = Math.round((12.5 + 0 + 7.25 + 3.1) * 100) / 100
    const expectedPcPaidEarned = Math.round((7.25 + 3.1) * 100) / 100

    {
      const { user, section } = await openViewsScreen()

      // Views & Earned metric cards
      const vMetric = readTopViewsMetric(section)
      expect(vMetric.value).toBe(fmtInt(expectedTotalViews))
      expect(vMetric.sub).toBe(specPostCountLabel(4, 5))

      const eMetric = readTopEarnedMetric(section)
      expect(eMetric.value).toBe(specUsd(expectedTotalEarned))
      expect(eMetric.sub).toBe(specReadAgeLine([tLocalPaid, tRemotePaid, null], Date.now()))

      // All accounts chip & per-account chips (labels, view sums, earnings suffix, and title tooltips)
      const chips = readAccountChips(section)
      const allChip = chips.find((c) => c.textContent?.includes('All accounts'))
      expect(allChip?.getAttribute('aria-pressed')).toBe('true')
      expect(allChip?.textContent).toContain(`${fmtInt(expectedTotalViews)} (5)`)

      const macPaidChip = chips.find((c) => c.textContent?.includes(specAccountChipLabel('youtube', 'macyt')))
      expect(macPaidChip?.textContent).toContain('10,000')
      expect(macPaidChip?.textContent).toContain(specUsd(12.5))
      expect(macPaidChip?.getAttribute('title')).toBe(`macyt: 10,000 views, ${specUsd(12.5)}`)

      const macZeroChip = chips.find((c) => c.textContent?.includes(specAccountChipLabel('instagram', 'maczero')))
      expect(macZeroChip?.textContent).toContain('1,500')
      expect(macZeroChip?.textContent).not.toContain('$')
      expect(macZeroChip?.getAttribute('title')).toBe('@maczero: 1,500 views, $0.00')

      const pcPaidChip = chips.find((c) => c.textContent?.includes(specAccountChipLabel('tiktok', 'pctt')))
      expect(pcPaidChip?.textContent).toContain('10,000')
      expect(pcPaidChip?.textContent).toContain(specUsd(expectedPcPaidEarned))
      expect(pcPaidChip?.getAttribute('title')).toBe(`pctt: 10,000 views, ${specUsd(expectedPcPaidEarned)}`)

      const pcUnkChip = chips.find((c) => c.textContent?.includes(specAccountChipLabel('youtube', 'pcunk')))
      expect(pcUnkChip?.textContent).toContain('Unknown')
      expect(pcUnkChip?.textContent).not.toContain('$')
      expect(pcUnkChip?.getAttribute('title')).toBe('pcunk: Unknown views, Unknown')

      // Sort bar labels and exclusive aria-pressed state
      const sortGroup = within(section).getByRole('group', { name: 'Sort posts' })
      const sortBtns = Array.from(sortGroup.querySelectorAll('button'))
      expect(sortBtns.map((b) => b.textContent?.trim())).toEqual([
        'Views',
        'Newest',
        'Earnings',
        'Likes',
        'Ratio',
        'Account'
      ])
      expect(sortBtns.filter((b) => b.getAttribute('aria-pressed') === 'true').map((b) => b.textContent?.trim())).toEqual([
        'Views'
      ])

      // Selecting pctt updates Earned card to $10.35 while All accounts chip keeps full merged totals
      await user.click(pcPaidChip!)
      await waitFor(() => {
        expect(readTopEarnedMetric(section).value).toBe(specUsd(expectedPcPaidEarned))
        expect(readAccountChips(section).find((c) => c.textContent?.includes('All accounts'))?.textContent).toContain(
          `${fmtInt(expectedTotalViews)} (5)`
        )
      })

      // Selecting pcunk (unknown views and unknown earnings) shows Unknown for both Views and Earned, and Not read yet
      await user.click(pcUnkChip!)
      await waitFor(() => {
        expect(readTopViewsMetric(section).value).toBe('Unknown')
        expect(readTopViewsMetric(section).sub).toBe('0 of 1 post read')
        expect(readTopEarnedMetric(section).value).toBe('Unknown')
        expect(readTopEarnedMetric(section).sub).toBe('Not read yet')
      })
    }

    cleanup()
    localStorage.clear()

    // Part B: Unlisted remote totals update Earned card, Read-age line, All accounts chip, and hide banner on single account
    const tLocalOld = minsAgo(4 * 60 + 20)
    const tUnlistedNew = minsAgo(35)
    bridge.localAccounts = [makeLocalAccount('mac_a', 'youtube', 'maca')]
    bridge.localPosts = [
      makeLocalRow({
        id: 1211,
        account: 'mac_a',
        handle: 'maca',
        platform: 'youtube',
        title: 'Mac Unlisted Companion',
        views: 1000,
        views_at: tLocalOld,
        read_at: tLocalOld,
        paid_usd: 2.5,
        earned_usd: 2.5,
        market_status: 'approved'
      })
    ]
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      accounts: [],
      posts: [],
      totals: {
        earnings: {
          views: 20000,
          views_with_warmups: 20000,
          posts: 5,
          tracked: 5,
          paid_usd: 9.75,
          est_usd: 0,
          last_tracked: tUnlistedNew
        },
        money: {
          approved_net_usd: 0,
          approved_posts: 0,
          approved_posts_read: 0,
          pending_net_usd: 0,
          pending_posts: 0,
          pending_posts_read: 0,
          synced_at: tUnlistedNew
        }
      }
    })
    {
      const { user, section } = await openViewsScreen()
      expect(readTopEarnedMetric(section).value).toBe(specUsd(2.5 + 9.75))
      expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([tLocalOld, tUnlistedNew], Date.now()))
      expect(readTopEarnedMetric(section).sub).toBe('Read 35 min ago')
      expect(readAccountChips(section).find((c) => c.textContent?.includes('All accounts'))?.textContent).toContain(
        '21,000 (6)'
      )
      expect(within(section).getByText(/other computer posts are not listed/i)).toBeTruthy()

      // Switch to local account maca -> Earned reverts to $2.50, Read reverts to 4 h ago, unlisted banner hides
      const macaChip = readAccountChips(section).find((c) => c.textContent?.includes(specAccountChipLabel('youtube', 'maca')))
      await user.click(macaChip!)
      await waitFor(() => {
        expect(readTopEarnedMetric(section).value).toBe(specUsd(2.5))
        expect(readTopEarnedMetric(section).sub).toBe('Read 4 h ago')
        expect(within(section).queryByText(/other computer posts are not listed/i)).toBeNull()
      })
    }

    cleanup()
    localStorage.clear()

    // Part C: Empty Views head + Refresh button disabled with no other computer, enabled when other computer is configured
    bridge.localAccounts = []
    bridge.localPosts = []
    bridge.remoteStatus = unconfiguredRemote()
    {
      const { section } = await openViewsScreen()
      expect(readTopViewsMetric(section)).toEqual({ value: '0', sub: '0 posts' })
      expect(readTopEarnedMetric(section)).toEqual({ value: '$0.00', sub: 'Not read yet' })
      const btn = within(section).getByRole('button', { name: /^refresh$/i }) as HTMLButtonElement
      expect(btn.disabled).toBe(true)
    }

    cleanup()
    localStorage.clear()

    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: null,
      fetchedAt: null,
      ageMinutes: null,
      offline: true,
      refreshError: 'Could not reach Studio PC.',
      accounts: [],
      posts: [],
      totals: null
    })
    {
      const { section } = await openViewsScreen()
      const btn = within(section).getByRole('button', { name: /^refresh$/i }) as HTMLButtonElement
      expect(btn.disabled).toBe(false)
      expect(within(section).getByText(/other computer unreachable/i)).toBeTruthy()
    }
  })

  // 13. UX413 recovery sequence: reachable -> unreachable -> Refresh pressed while still unreachable -> answers again
  it('13. UX413: Refresh recovery sequence (reachable -> unreachable -> recovery while still marked unreachable)', async () => {
    // What a person must see at each step:
    // - Start: both computers' rows, combined totals, newest reading time, no unreachable line.
    // - Click 1 (reachable): 1 views-refresh + 1 other-computer-status --refresh leave the app; new numbers appear,
    //   remote row keeps its own older read time, no unreachable line, Refresh becomes usable again.
    // - Click 2 (unreachable): 1 views-refresh + 1 other-computer-status --refresh leave the app; last remote row and
    //   its older read time stay visible, one short unreachable line appears, Refresh becomes usable again.
    // - Click 3 (pressed while still marked unreachable; remote answers again): 1 views-refresh +
    //   1 other-computer-status --refresh leave the app; new remote rows and updated numbers appear,
    //   the unreachable line disappears, and totals/Read-age match the recovered merged set.
    const minsAgo = (m: number) => new Date(Date.now() - (m * 60_000 + 30_000)).toISOString()
    const t3h = minsAgo(3 * 60 + 20)
    const t2h = minsAgo(2 * 60 + 20)
    const t1h = minsAgo(1 * 60 + 20)
    const t15m = minsAgo(15)
    const t12m = minsAgo(12)
    const t8m = minsAgo(8)

    bridge.localAccounts = [makeLocalAccount('mac_rec', 'youtube', 'macrec')]
    bridge.localPosts = [
      makeLocalRow({
        id: 1301,
        account: 'mac_rec',
        handle: 'macrec',
        platform: 'youtube',
        title: 'Local Recovery Clip',
        views: 1000,
        views_at: t3h,
        read_at: t3h
      })
    ]
    let remoteCopy = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: t2h,
      fetchedAt: t2h,
      ageMinutes: 140,
      stale: true,
      offline: false,
      posts: [
        makeRemotePostRecord({
          id: 1302,
          account: 'pc_rec',
          handle: 'pcrec',
          platform: 'tiktok',
          title: 'Remote v1 Clip',
          url: 'https://www.tiktok.com/@pcrec/video/7400000000000001302',
          views: 5000,
          views_at: t2h
        })
      ]
    })
    bridge.remoteStatus = remoteCopy

    const { user, section } = await openViewsScreen()
    expect(readTopViewsMetric(section)).toEqual({ value: '6,000', sub: '2 posts' })
    expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([t3h, t2h], Date.now()))
    expect(within(section).queryByText(/unreachable|offline|could not reach/i)).toBeNull()

    const countCalls = () => ({
      localRefresh: bridge.botCalls.filter((c) => c.verb === 'views-refresh').length,
      remoteRefresh: bridge.botCalls.filter((c) => c.verb === 'other-computer-status' && c.args.includes('--refresh')).length
    })

    const waitRefreshReady = async () => {
      await waitFor(
        () => {
          const btn = within(section).getByRole('button', { name: /^refresh$/i }) as HTMLButtonElement
          expect(btn.disabled).toBe(false)
          expect(btn.getAttribute('aria-busy')).toBe('false')
        },
        { timeout: 3000 }
      )
    }

    // Step 1: Reachable refresh
    let step = 0
    bridge.onViewsRefresh = async () => {
      step += 1
      const nowIso = new Date().toISOString()
      if (step === 1) {
        bridge.localPosts = [
          makeLocalRow({
            id: 1301,
            account: 'mac_rec',
            handle: 'macrec',
            platform: 'youtube',
            title: 'Local Recovery Clip',
            views: 1200,
            views_at: t15m,
            read_at: t15m
          })
        ]
      } else if (step === 2) {
        bridge.localPosts = [
          makeLocalRow({
            id: 1301,
            account: 'mac_rec',
            handle: 'macrec',
            platform: 'youtube',
            title: 'Local Recovery Clip',
            views: 1250,
            views_at: t15m,
            read_at: t15m
          })
        ]
      }
      bridge.refreshState = {
        ...idleRefreshState(),
        run_id: `rec-${step}`,
        running: false,
        started_at: nowIso,
        updated_at: nowIso,
        finished_at: nowIso,
        total: 1,
        checked: 1,
        updated: step <= 2 ? 1 : 0,
        results: {}
      }
      return { ok: true, started: true, already_running: false, ...bridge.refreshState }
    }

    let remoteStep = 0
    bridge.onOtherComputerStatus = async (isRefresh: boolean) => {
      if (!isRefresh) return remoteCopy
      remoteStep += 1
      if (remoteStep === 1) {
        remoteCopy = makeRemoteStatus({
          computer: 'Studio PC',
          statusTime: t1h,
          fetchedAt: new Date().toISOString(),
          ageMinutes: 80,
          stale: true,
          offline: false,
          refreshed: true,
          posts: [
            makeRemotePostRecord({
              id: 1302,
              account: 'pc_rec',
              handle: 'pcrec',
              platform: 'tiktok',
              title: 'Remote v1 Clip',
              url: 'https://www.tiktok.com/@pcrec/video/7400000000000001302',
              views: 5400,
              views_at: t1h
            })
          ]
        })
        return remoteCopy
      }
      if (remoteStep === 2) {
        // Unreachable: keeps last cached Remote v1 Clip with 1 h ago read time
        remoteCopy = makeRemoteStatus({
          computer: 'Studio PC',
          statusTime: t1h,
          fetchedAt: t1h,
          ageMinutes: 80,
          stale: true,
          offline: true,
          refreshed: false,
          refreshError: 'Could not reach Studio PC.',
          posts: [
            makeRemotePostRecord({
              id: 1302,
              account: 'pc_rec',
              handle: 'pcrec',
              platform: 'tiktok',
              title: 'Remote v1 Clip',
              url: 'https://www.tiktok.com/@pcrec/video/7400000000000001302',
              views: 5400,
              views_at: t1h
            })
          ]
        })
        return remoteCopy
      }
      // Step 3: Recovered! New numbers + new row, offline false
      remoteCopy = makeRemoteStatus({
        computer: 'Studio PC',
        statusTime: t8m,
        fetchedAt: new Date().toISOString(),
        ageMinutes: 8,
        stale: false,
        offline: false,
        refreshed: true,
        refreshError: null,
        posts: [
          makeRemotePostRecord({
            id: 1302,
            account: 'pc_rec',
            handle: 'pcrec',
            platform: 'tiktok',
            title: 'Remote v1 Clip',
            url: 'https://www.tiktok.com/@pcrec/video/7400000000000001302',
            views: 8100,
            views_at: t12m
          }),
          makeRemotePostRecord({
            id: 1303,
            account: 'pc_rec',
            handle: 'pcrec',
            platform: 'tiktok',
            title: 'Remote v2 Recovered Clip',
            url: 'https://www.tiktok.com/@pcrec/video/7400000000000001303',
            views: 2900,
            views_at: t8m
          })
        ]
      })
      return remoteCopy
    }

    // Click 1: Reachable
    bridge.botCalls.length = 0
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
    await waitRefreshReady()
    expect(countCalls()).toEqual({ localRefresh: 1, remoteRefresh: 1 })
    expect(readTopViewsMetric(section)).toEqual({ value: '6,600', sub: '2 posts' })
    expect(findRowByTitle(section, 'Remote v1 Clip').textContent).toContain('5,400')
    expect(findRowByTitle(section, 'Remote v1 Clip').textContent).toContain('1 h ago')
    expect(within(section).queryByText(/unreachable|offline|could not reach/i)).toBeNull()

    // Click 2: Unreachable
    bridge.botCalls.length = 0
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
    await waitRefreshReady()
    expect(countCalls()).toEqual({ localRefresh: 1, remoteRefresh: 1 })
    expect(readTopViewsMetric(section)).toEqual({ value: '6,650', sub: '2 posts' })
    const offlineRow = findRowByTitle(section, 'Remote v1 Clip')
    expect(offlineRow.textContent).toContain('5,400')
    expect(offlineRow.textContent).toContain('1 h ago')
    expect(offlineRow.textContent).not.toContain('just now')
    expect(within(section).getByText(/unreachable|offline|could not reach/i)).toBeTruthy()

    // Click 3: Pressed while STILL marked unreachable -> remote answers again and recovers
    bridge.botCalls.length = 0
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
    await waitRefreshReady()
    expect(countCalls()).toEqual({ localRefresh: 1, remoteRefresh: 1 })
    expect(readTopViewsMetric(section)).toEqual({ value: '12,250', sub: '3 posts' })
    expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([t15m, t12m, t8m], Date.now()))
    expect(readTopEarnedMetric(section).sub).toBe('Read 8 min ago')
    expect(findRowByTitle(section, 'Remote v1 Clip').textContent).toContain('8,100')
    expect(findRowByTitle(section, 'Remote v1 Clip').textContent).toContain('12 min ago')
    expect(findRowByTitle(section, 'Remote v2 Recovered Clip').textContent).toContain('2,900')
    expect(findRowByTitle(section, 'Remote v2 Recovered Clip').textContent).toContain('8 min ago')
    expect(within(section).queryByText(/unreachable|offline|could not reach/i)).toBeNull()
  })

  // 14. UX413: This computer's own reading fails to start while the other computer answers
  it('14. UX413: when local Refresh fails to start, other computer still refreshes and its new rows and totals appear alongside the local error', async () => {
    // What a person must see:
    // - Clicking Refresh sends 1 views-refresh and 1 other-computer-status --refresh.
    // - Local failure message ("Local bot database is busy.") appears in an alert banner.
    // - Other computer's updated row, brand-new row, combined totals, and Read-age all update cleanly.
    // - No unreachable banner for the other computer, and Refresh becomes usable again.
    const minsAgo = (m: number) => new Date(Date.now() - (m * 60_000 + 30_000)).toISOString()
    const t4h = minsAgo(4 * 60 + 20)
    const t3h = minsAgo(3 * 60 + 20)
    const t14m = minsAgo(14)
    const t10m = minsAgo(10)

    bridge.localAccounts = [makeLocalAccount('mac_err', 'youtube', 'macerr')]
    bridge.localPosts = [
      makeLocalRow({
        id: 1401,
        account: 'mac_err',
        handle: 'macerr',
        platform: 'youtube',
        title: 'Local FailStart Clip',
        views: 1500,
        views_at: t4h,
        read_at: t4h
      })
    ]
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: t3h,
      fetchedAt: t3h,
      ageMinutes: 200,
      stale: true,
      posts: [
        makeRemotePostRecord({
          id: 1402,
          account: 'pc_ok',
          handle: 'pcok',
          platform: 'youtube',
          title: 'Remote Answers Clip',
          url: 'https://www.youtube.com/watch?v=remAns01402',
          views: 3000,
          views_at: t3h
        })
      ]
    })

    const { user, section } = await openViewsScreen()
    expect(readTopViewsMetric(section)).toEqual({ value: '4,500', sub: '2 posts' })

    bridge.onViewsRefresh = async () => ({
      ok: false,
      code: 'db_locked',
      error: 'Local bot database is busy.'
    })
    bridge.onOtherComputerStatus = async () =>
      makeRemoteStatus({
        computer: 'Studio PC',
        statusTime: t10m,
        fetchedAt: new Date().toISOString(),
        ageMinutes: 10,
        stale: false,
        offline: false,
        refreshed: true,
        posts: [
          makeRemotePostRecord({
            id: 1402,
            account: 'pc_ok',
            handle: 'pcok',
            platform: 'youtube',
            title: 'Remote Answers Clip',
            url: 'https://www.youtube.com/watch?v=remAns01402',
            views: 4700,
            views_at: t14m
          }),
          makeRemotePostRecord({
            id: 1403,
            account: 'pc_ok',
            handle: 'pcok',
            platform: 'youtube',
            title: 'Remote Fresh While Local Failed',
            url: 'https://www.youtube.com/watch?v=remAns01403',
            views: 1300,
            views_at: t10m
          })
        ]
      })

    bridge.botCalls.length = 0
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))

    await waitFor(() => {
      const btn = within(section).getByRole('button', { name: /^refresh$/i }) as HTMLButtonElement
      expect(btn.disabled).toBe(false)
      expect(btn.getAttribute('aria-busy')).toBe('false')
    })

    expect(bridge.botCalls.filter((c) => c.verb === 'views-refresh')).toHaveLength(1)
    expect(
      bridge.botCalls.filter((c) => c.verb === 'other-computer-status' && c.args.includes('--refresh'))
    ).toHaveLength(1)

    // Local error is shown to the user
    const alert = within(section).getByRole('alert')
    expect(alert.textContent).toContain('Local bot database is busy.')

    // Other computer's updated rows and totals appear cleanly alongside preserved local row
    expect(readTopViewsMetric(section)).toEqual({ value: '7,500', sub: '3 posts' })
    expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([t4h, t14m, t10m], Date.now()))
    expect(readTopEarnedMetric(section).sub).toBe('Read 10 min ago')
    expect(findRowByTitle(section, 'Local FailStart Clip').textContent).toContain('1,500')
    expect(findRowByTitle(section, 'Remote Answers Clip').textContent).toContain('4,700')
    expect(findRowByTitle(section, 'Remote Answers Clip').textContent).toContain('14 min ago')
    expect(findRowByTitle(section, 'Remote Fresh While Local Failed').textContent).toContain('1,300')
    expect(within(section).queryByText(/unreachable|offline/i)).toBeNull()
  })

  // 15. UX413: This computer has no posts -> Refresh is enabled, asks both computers, shows updated remote rows
  it('15. UX413: when this computer has 0 posts, Refresh asks for other computer newest status and updates rows and totals', async () => {
    // What a person must see:
    // - Start with 0 local posts and 1 remote post (2,200 views, 3 h ago): Refresh is enabled, no empty state.
    // - Clicking Refresh sends 1 other-computer-status --refresh (and 1 views-refresh) in the same click.
    // - Updated remote views (2,950, 22 min ago) and new remote post (1,050, 19 min ago) appear -> 4,000 views, 2 posts,
    //   Read 19 min ago (not Read just now), and Refresh becomes usable again.
    const minsAgo = (m: number) => new Date(Date.now() - (m * 60_000 + 30_000)).toISOString()
    const t3h = minsAgo(3 * 60 + 20)
    const t22m = minsAgo(22)
    const t19m = minsAgo(19)

    bridge.localAccounts = []
    bridge.localPosts = []
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: t3h,
      fetchedAt: t3h,
      ageMinutes: 200,
      stale: true,
      posts: [
        makeRemotePostRecord({
          id: 1501,
          account: 'pc_only',
          handle: 'pconly',
          platform: 'tiktok',
          title: 'Remote Only Initial',
          url: 'https://www.tiktok.com/@pconly/video/7400000000000001501',
          views: 2200,
          views_at: t3h
        })
      ]
    })

    const { user, section } = await openViewsScreen()
    expect(readTopViewsMetric(section)).toEqual({ value: '2,200', sub: '1 post' })
    expect(readTopEarnedMetric(section).sub).toBe('Read 3 h ago')
    const btnBefore = within(section).getByRole('button', { name: /^refresh$/i }) as HTMLButtonElement
    expect(btnBefore.disabled).toBe(false)

    const nowIso = new Date().toISOString()
    bridge.onViewsRefresh = async () => {
      bridge.refreshState = {
        ...idleRefreshState(),
        run_id: 'zero-local-1',
        running: false,
        started_at: nowIso,
        updated_at: nowIso,
        finished_at: nowIso,
        total: 0,
        checked: 0,
        updated: 0,
        results: {}
      }
      return { ok: true, started: true, already_running: false, ...bridge.refreshState }
    }
    bridge.onOtherComputerStatus = async () =>
      makeRemoteStatus({
        computer: 'Studio PC',
        statusTime: t19m,
        fetchedAt: nowIso,
        ageMinutes: 19,
        stale: false,
        offline: false,
        refreshed: true,
        posts: [
          makeRemotePostRecord({
            id: 1501,
            account: 'pc_only',
            handle: 'pconly',
            platform: 'tiktok',
            title: 'Remote Only Initial',
            url: 'https://www.tiktok.com/@pconly/video/7400000000000001501',
            views: 2950,
            views_at: t22m
          }),
          makeRemotePostRecord({
            id: 1502,
            account: 'pc_only',
            handle: 'pconly',
            platform: 'tiktok',
            title: 'Remote Only Added',
            url: 'https://www.tiktok.com/@pconly/video/7400000000000001502',
            views: 1050,
            views_at: t19m
          })
        ]
      })

    bridge.botCalls.length = 0
    await user.click(btnBefore)

    await waitFor(() => {
      const btn = within(section).getByRole('button', { name: /^refresh$/i }) as HTMLButtonElement
      expect(btn.disabled).toBe(false)
      expect(btn.getAttribute('aria-busy')).toBe('false')
      expect(readTopViewsMetric(section).value).toBe('4,000')
    })

    expect(bridge.botCalls.filter((c) => c.verb === 'views-refresh')).toHaveLength(1)
    expect(
      bridge.botCalls.filter((c) => c.verb === 'other-computer-status' && c.args.includes('--refresh'))
    ).toHaveLength(1)
    expect(readTopViewsMetric(section)).toEqual({ value: '4,000', sub: '2 posts' })
    expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([t22m, t19m], Date.now()))
    expect(readTopEarnedMetric(section).sub).toBe('Read 19 min ago')
    expect(findRowByTitle(section, 'Remote Only Initial').textContent).toContain('2,950')
    expect(findRowByTitle(section, 'Remote Only Initial').textContent).toContain('22 min ago')
    expect(findRowByTitle(section, 'Remote Only Added').textContent).toContain('1,050')
    expect(within(section).queryByText(/no posts online yet/i)).toBeNull()
  })

  // 16. UX413: Other computer is slow and this computer finishes first
  it('16. UX413: when other computer is slow and this computer finishes first, Refresh stays busy without dropping old remote rows and updates when remote arrives', async () => {
    // What a person must see:
    // - Clicking Refresh sends 1 views-refresh and 1 other-computer-status --refresh immediately.
    // - Local finishes first (1,800 views, 5 min ago) while remote is still in flight:
    //   - Refresh remains disabled / busy (aria-busy="true"), preventing a duplicate request.
    //   - The prior remote row (3,000 views, 3 h ago) stays visible on screen, never blanked.
    //   - Local's fresh count (1,800) is already shown.
    // - When the slow remote answer finally arrives (4,600 at 16 min ago + new row 400 at 11 min ago):
    //   - Totals update to 6,800 views / 3 posts, Read 5 min ago, both remote rows show their own read times,
    //     Refresh becomes usable again, and still only 1 remote request was sent.
    const minsAgo = (m: number) => new Date(Date.now() - (m * 60_000 + 30_000)).toISOString()
    const t3h = minsAgo(3 * 60 + 20)
    const t2h = minsAgo(2 * 60 + 20)
    const t16m = minsAgo(16)
    const t11m = minsAgo(11)
    const t5m = minsAgo(5)

    bridge.localAccounts = [makeLocalAccount('mac_fast', 'youtube', 'macfast')]
    bridge.localPosts = [
      makeLocalRow({
        id: 1601,
        account: 'mac_fast',
        handle: 'macfast',
        platform: 'youtube',
        title: 'Local Fast Clip',
        views: 1000,
        views_at: t2h,
        read_at: t2h
      })
    ]
    bridge.remoteStatus = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: t3h,
      fetchedAt: t3h,
      ageMinutes: 200,
      stale: true,
      posts: [
        makeRemotePostRecord({
          id: 1602,
          account: 'pc_slow',
          handle: 'pcslow',
          platform: 'instagram',
          title: 'Remote Slow Clip',
          url: 'https://www.instagram.com/reel/remSlow1602/',
          views: 3000,
          views_at: t3h
        })
      ]
    })

    const { user, section } = await openViewsScreen()
    expect(readTopViewsMetric(section)).toEqual({ value: '4,000', sub: '2 posts' })

    const slowRemoteGate = deferred<OtherComputerStatusSuccess>()
    const nowIso = new Date().toISOString()
    bridge.onViewsRefresh = async () => {
      bridge.localPosts = [
        makeLocalRow({
          id: 1601,
          account: 'mac_fast',
          handle: 'macfast',
          platform: 'youtube',
          title: 'Local Fast Clip',
          views: 1800,
          views_at: t5m,
          read_at: t5m
        })
      ]
      bridge.refreshState = {
        ...idleRefreshState(),
        run_id: 'fast-local-1',
        running: false,
        started_at: nowIso,
        updated_at: nowIso,
        finished_at: nowIso,
        total: 1,
        checked: 1,
        updated: 1,
        results: {}
      }
      return { ok: true, started: true, already_running: false, ...bridge.refreshState }
    }
    bridge.onOtherComputerStatus = async () => slowRemoteGate.promise

    bridge.botCalls.length = 0
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))

    // Local finishes immediately while remote is still pending
    await waitFor(() => {
      expect(findRowByTitle(section, 'Local Fast Clip').textContent).toContain('1,800')
    })

    // While slow remote is still in flight: Refresh is busy/disabled and prior remote row stays visible
    const busyBtn = within(section).getByRole('button', { name: /refreshing/i }) as HTMLButtonElement
    expect(busyBtn.disabled).toBe(true)
    expect(busyBtn.getAttribute('aria-busy')).toBe('true')
    expect(findRowByTitle(section, 'Remote Slow Clip').textContent).toContain('3,000')
    expect(findRowByTitle(section, 'Remote Slow Clip').textContent).toContain('3 h ago')
    expect(bridge.botCalls.filter((c) => c.verb === 'views-refresh')).toHaveLength(1)
    expect(
      bridge.botCalls.filter((c) => c.verb === 'other-computer-status' && c.args.includes('--refresh'))
    ).toHaveLength(1)

    // Now the slow other computer finishes
    await act(async () => {
      slowRemoteGate.resolve(
        makeRemoteStatus({
          computer: 'Studio PC',
          statusTime: t11m,
          fetchedAt: new Date().toISOString(),
          ageMinutes: 11,
          stale: false,
          offline: false,
          refreshed: true,
          posts: [
            makeRemotePostRecord({
              id: 1602,
              account: 'pc_slow',
              handle: 'pcslow',
              platform: 'instagram',
              title: 'Remote Slow Clip',
              url: 'https://www.instagram.com/reel/remSlow1602/',
              views: 4600,
              views_at: t16m
            }),
            makeRemotePostRecord({
              id: 1603,
              account: 'pc_slow',
              handle: 'pcslow',
              platform: 'instagram',
              title: 'Remote Slow Arrived',
              url: 'https://www.instagram.com/reel/remSlow1603/',
              views: 400,
              views_at: t11m
            })
          ]
        })
      )
    })

    await waitFor(() => {
      const btn = within(section).getByRole('button', { name: /^refresh$/i }) as HTMLButtonElement
      expect(btn.disabled).toBe(false)
      expect(btn.getAttribute('aria-busy')).toBe('false')
    })

    expect(readTopViewsMetric(section)).toEqual({ value: '6,800', sub: '3 posts' })
    expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([t5m, t16m, t11m], Date.now()))
    expect(readTopEarnedMetric(section).sub).toBe('Read 5 min ago')
    expect(findRowByTitle(section, 'Local Fast Clip').textContent).toContain('1,800')
    expect(findRowByTitle(section, 'Remote Slow Clip').textContent).toContain('4,600')
    expect(findRowByTitle(section, 'Remote Slow Clip').textContent).toContain('16 min ago')
    expect(findRowByTitle(section, 'Remote Slow Arrived').textContent).toContain('400')
    expect(findRowByTitle(section, 'Remote Slow Arrived').textContent).toContain('11 min ago')
    expect(
      bridge.botCalls.filter((c) => c.verb === 'other-computer-status' && c.args.includes('--refresh'))
    ).toHaveLength(1)
  })

  // 17. UX413: Other computer is not set up at all -> Refresh sends 0 requests to it and shows no line about it
  it('17. UX413: when no other computer is set up, Refresh refreshes local only with 0 remote requests and no line about another computer', async () => {
    // What a person must see:
    // - Clicking Refresh sends 1 views-refresh and 0 other-computer-status calls.
    // - Local row updates to 3,100 views (read 2 min ago), totals show 3,100 / 1 post / Read 2 min ago.
    // - No text anywhere in Views mentions another computer, unreachable, or not listed.
    const minsAgo = (m: number) => new Date(Date.now() - (m * 60_000 + 30_000)).toISOString()
    const t45m = minsAgo(45)
    const t2m = minsAgo(2)

    bridge.localAccounts = [makeLocalAccount('mac_solo', 'youtube', 'macsolo')]
    bridge.localPosts = [
      makeLocalRow({
        id: 1701,
        account: 'mac_solo',
        handle: 'macsolo',
        platform: 'youtube',
        title: 'Solo Mac Clip',
        views: 2400,
        views_at: t45m,
        read_at: t45m
      })
    ]
    bridge.remoteStatus = unconfiguredRemote()

    const { user, section } = await openViewsScreen()
    expect(readTopViewsMetric(section)).toEqual({ value: '2,400', sub: '1 post' })
    expect(readTopEarnedMetric(section).sub).toBe('Read 45 min ago')

    const nowIso = new Date().toISOString()
    bridge.onViewsRefresh = async () => {
      bridge.localPosts = [
        makeLocalRow({
          id: 1701,
          account: 'mac_solo',
          handle: 'macsolo',
          platform: 'youtube',
          title: 'Solo Mac Clip',
          views: 3100,
          views_at: t2m,
          read_at: t2m
        })
      ]
      bridge.refreshState = {
        ...idleRefreshState(),
        run_id: 'solo-1',
        running: false,
        started_at: nowIso,
        updated_at: nowIso,
        finished_at: nowIso,
        total: 1,
        checked: 1,
        updated: 1,
        results: {}
      }
      return { ok: true, started: true, already_running: false, ...bridge.refreshState }
    }

    bridge.botCalls.length = 0
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))

    await waitFor(() => {
      const btn = within(section).getByRole('button', { name: /^refresh$/i }) as HTMLButtonElement
      expect(btn.disabled).toBe(false)
      expect(btn.getAttribute('aria-busy')).toBe('false')
      expect(readTopViewsMetric(section).value).toBe('3,100')
    })

    // Zero requests to other-computer-status!
    expect(bridge.botCalls.filter((c) => c.verb === 'views-refresh')).toHaveLength(1)
    expect(bridge.botCalls.filter((c) => c.verb === 'other-computer-status')).toHaveLength(0)

    expect(readTopViewsMetric(section)).toEqual({ value: '3,100', sub: '1 post' })
    expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([t2m], Date.now()))
    expect(readTopEarnedMetric(section).sub).toBe('Read 2 min ago')
    expect(findRowByTitle(section, 'Solo Mac Clip').textContent).toContain('3,100')
    expect(section.textContent ?? '').not.toMatch(/other computer|unreachable|not listed/i)
  })

  // 18. Theme 1a (UX405, UX406, UX413): Every Refresh message clears on a later good Refresh
  it('18. UX405/UX406/UX413: every Refresh message (could not start, blocked, partial failure, remote unreachable, progress) clears after a later good Refresh', async () => {
    const minsAgo = (m: number) => new Date(Date.now() - (m * 60_000 + 30_000)).toISOString()
    const t2h = minsAgo(2 * 60 + 20)
    const t1h = minsAgo(1 * 60 + 20)

    bridge.localAccounts = [makeLocalAccount('mac_msg', 'youtube', 'macmsg')]
    bridge.localPosts = [
      makeLocalRow({
        id: 1801,
        account: 'mac_msg',
        handle: 'macmsg',
        platform: 'youtube',
        title: 'GoodClear Local Clip',
        views: 1000,
        views_at: t2h,
        read_at: t2h
      })
    ]
    let remoteDoc = makeRemoteStatus({
      computer: 'Studio PC',
      statusTime: t1h,
      fetchedAt: t1h,
      ageMinutes: 80,
      stale: true,
      offline: false,
      posts: [
        makeRemotePostRecord({
          id: 1802,
          account: 'pc_msg',
          handle: 'pcmsg',
          platform: 'tiktok',
          title: 'GoodClear Remote Clip',
          url: 'https://www.tiktok.com/@pcmsg/video/7400000000000001802',
          views: 2500,
          views_at: t1h
        })
      ]
    })
    bridge.remoteStatus = remoteDoc

    const { user, section } = await openViewsScreen()

    const waitRefreshEnabled = async () => {
      await waitFor(
        () => {
          const btn = within(section).getByRole('button', { name: /^refresh$/i }) as HTMLButtonElement
          expect(btn.disabled).toBe(false)
          expect(btn.getAttribute('aria-busy')).toBe('false')
        },
        { timeout: 3000 }
      )
    }

    const setRemoteReachable = () => {
      bridge.onOtherComputerStatus = async () => {
        remoteDoc = makeRemoteStatus({
          computer: 'Studio PC',
          statusTime: t1h,
          fetchedAt: new Date().toISOString(),
          ageMinutes: 80,
          stale: true,
          offline: false,
          refreshed: true,
          refreshError: null,
          posts: remoteDoc.posts
        })
        return remoteDoc
      }
    }

    const setGoodRefresh = (runId: string) => {
      bridge.onViewsRefresh = async () => {
        const nowIso = new Date().toISOString()
        const good: ViewsRefreshState = {
          ...idleRefreshState(),
          run_id: runId,
          running: false,
          started_at: nowIso,
          updated_at: nowIso,
          finished_at: nowIso,
          total: 1,
          checked: 1,
          updated: 1,
          failed: 0,
          results: {}
        }
        bridge.refreshState = good
        return { ok: true, started: true, already_running: false, ...good }
      }
    }

    // 1) Could not start + remote unreachable -> later good Refresh clears both
    bridge.onViewsRefresh = async () => ({
      ok: false,
      code: 'db_locked',
      error: 'Local bot database is busy.'
    })
    bridge.onOtherComputerStatus = async () => {
      remoteDoc = makeRemoteStatus({
        computer: 'Studio PC',
        statusTime: t1h,
        fetchedAt: t1h,
        ageMinutes: 80,
        stale: true,
        offline: true,
        refreshed: false,
        refreshError: 'Could not reach Studio PC.',
        posts: remoteDoc.posts
      })
      return remoteDoc
    }
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
    await waitRefreshEnabled()
    expect(within(section).getByText('Local bot database is busy.')).toBeTruthy()
    expect(within(section).getByText(/other computer unreachable/i)).toBeTruthy()

    setRemoteReachable()
    setGoodRefresh('good-after-start-fail')
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
    await waitRefreshEnabled()
    expect(within(section).getByText('Updated 1.')).toBeTruthy()
    expect(within(section).queryByText('Local bot database is busy.')).toBeNull()
    expect(within(section).queryByText(/other computer unreachable/i)).toBeNull()
    expect(within(section).queryByRole('alert')).toBeNull()

    // 2) Stopped by a block -> later good Refresh with live progress clears block and then clears progress
    bridge.onViewsRefresh = async () => {
      const nowIso = new Date().toISOString()
      const blocked: ViewsRefreshState = {
        ...idleRefreshState(),
        run_id: 'blocked-1',
        running: false,
        started_at: nowIso,
        updated_at: nowIso,
        finished_at: nowIso,
        total: 1,
        checked: 0,
        updated: 0,
        stopped_reason: 'blocked',
        message: 'Stopped: YouTube asked for verification.',
        results: {}
      }
      bridge.refreshState = blocked
      return { ok: true, started: true, already_running: false, ...blocked }
    }
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
    await waitRefreshEnabled()
    expect(within(section).getByText('Stopped: YouTube asked for verification.')).toBeTruthy()

    let pollCount = 0
    bridge.onViewsRefresh = async () => {
      const nowIso = new Date().toISOString()
      const prog: ViewsRefreshState = {
        ...idleRefreshState(),
        run_id: 'good-prog',
        running: true,
        started_at: nowIso,
        updated_at: nowIso,
        total: 2,
        checked: 1,
        updated: 1,
        results: {}
      }
      bridge.refreshState = prog
      return { ok: true, started: true, already_running: false, ...prog }
    }
    const origImpl = ipc.invoke.getMockImplementation()!
    ipc.invoke.mockImplementation(async (cmd: string, payload?: Record<string, unknown>) => {
      if (cmd === 'bot_app' && payload?.verb === 'views-refresh-status' && bridge.refreshState.run_id === 'good-prog') {
        pollCount += 1
        if (pollCount === 1) return { ok: true, ...bridge.refreshState }
        const finished: ViewsRefreshState = {
          ...bridge.refreshState,
          running: false,
          finished_at: new Date().toISOString(),
          checked: 2,
          updated: 2
        }
        bridge.refreshState = finished
        return { ok: true, ...finished }
      }
      return origImpl(cmd, payload)
    })

    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
    await waitFor(() => {
      expect(within(section).getByText(/Reading public counts \(1 of 2 checked, 1 updated\)/i)).toBeTruthy()
      expect(within(section).queryByText('Stopped: YouTube asked for verification.')).toBeNull()
    })
    await waitRefreshEnabled()
    expect(within(section).queryByText(/Reading public counts/i)).toBeNull()
    expect(within(section).getByText('Updated 2.')).toBeTruthy()
    expect(within(section).queryByRole('alert')).toBeNull()

    // 3) Some posts failed -> later good Refresh clears "1 could not be read."
    bridge.onViewsRefresh = async () => {
      const nowIso = new Date().toISOString()
      const partialFail: ViewsRefreshState = {
        ...idleRefreshState(),
        run_id: 'partial-fail-1',
        running: false,
        started_at: nowIso,
        updated_at: nowIso,
        finished_at: nowIso,
        total: 1,
        checked: 1,
        updated: 0,
        failed: 1,
        results: {}
      }
      bridge.refreshState = partialFail
      return { ok: true, started: true, already_running: false, ...partialFail }
    }
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
    await waitRefreshEnabled()
    expect(within(section).getByText(/1 could not be read/i)).toBeTruthy()

    setGoodRefresh('good-after-partial-fail')
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
    await waitRefreshEnabled()
    expect(within(section).getByText('Updated 1.')).toBeTruthy()
    expect(within(section).queryByText(/1 could not be read/i)).toBeNull()
    expect(within(section).queryByRole('alert')).toBeNull()
  })

  // 19. Theme 1b (UX405, UX406, UX413): A later different failure replaces the previous Refresh message cleanly
  it('19. UX405/UX406/UX413: a later different failure clears the earlier blocked, partial-failure, or could-not-start message', async () => {
    const minsAgo = (m: number) => new Date(Date.now() - (m * 60_000 + 30_000)).toISOString()
    const t2h = minsAgo(2 * 60 + 20)

    bridge.localAccounts = [makeLocalAccount('mac_df', 'youtube', 'macdf')]
    bridge.localPosts = [
      makeLocalRow({
        id: 1851,
        account: 'mac_df',
        handle: 'macdf',
        platform: 'youtube',
        title: 'DiffFail Local Clip',
        views: 1000,
        views_at: t2h,
        read_at: t2h
      })
    ]
    bridge.remoteStatus = unconfiguredRemote()

    const { user, section } = await openViewsScreen()

    const waitRefreshEnabled = async () => {
      await waitFor(
        () => {
          const btn = within(section).getByRole('button', { name: /^refresh$/i }) as HTMLButtonElement
          expect(btn.disabled).toBe(false)
          expect(btn.getAttribute('aria-busy')).toBe('false')
        },
        { timeout: 3000 }
      )
    }

    // 1) Stopped by a block -> later could-not-start failure MUST clear the stale block message
    bridge.onViewsRefresh = async () => {
      const nowIso = new Date().toISOString()
      const blocked: ViewsRefreshState = {
        ...idleRefreshState(),
        run_id: 'df-block',
        running: false,
        started_at: nowIso,
        updated_at: nowIso,
        finished_at: nowIso,
        total: 1,
        checked: 0,
        updated: 0,
        stopped_reason: 'blocked',
        message: 'Stopped: YouTube asked for verification.',
        results: {}
      }
      bridge.refreshState = blocked
      return { ok: true, started: true, already_running: false, ...blocked }
    }
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
    await waitRefreshEnabled()
    expect(within(section).getByText('Stopped: YouTube asked for verification.')).toBeTruthy()

    bridge.onViewsRefresh = async () => ({
      ok: false,
      code: 'worker_missing',
      error: 'Worker binary missing.'
    })
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
    await waitRefreshEnabled()
    expect(within(section).getByText('Worker binary missing.')).toBeTruthy()
    expect(within(section).queryByText('Stopped: YouTube asked for verification.')).toBeNull()

    // 2) Could-not-start -> later partial failure MUST clear "Worker binary missing."
    bridge.onViewsRefresh = async () => {
      const nowIso = new Date().toISOString()
      const partialFail: ViewsRefreshState = {
        ...idleRefreshState(),
        run_id: 'df-partial',
        running: false,
        started_at: nowIso,
        updated_at: nowIso,
        finished_at: nowIso,
        total: 1,
        checked: 1,
        updated: 0,
        failed: 1,
        results: {}
      }
      bridge.refreshState = partialFail
      return { ok: true, started: true, already_running: false, ...partialFail }
    }
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
    await waitRefreshEnabled()
    expect(within(section).getByText(/1 could not be read/i)).toBeTruthy()
    expect(within(section).queryByText('Worker binary missing.')).toBeNull()

    // 3) Partial failure -> later could-not-start failure MUST clear "1 could not be read."
    bridge.onViewsRefresh = async () => ({
      ok: false,
      code: 'disk_full',
      error: 'Disk full.'
    })
    await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
    await waitRefreshEnabled()
    expect(within(section).getByText('Disk full.')).toBeTruthy()
    expect(within(section).queryByText(/1 could not be read/i)).toBeNull()
  })

  // 20. Theme 2 (UX404, UX405, UX406, UX413): A failed or offline reading is NOT a reading,
  //     with and without read_at in the answer, checked BOTH while Refresh is running (progress) and after finish.
  it('20. UX404/UX405/UX406/UX413: failed and offline readings (with and without time) during running Refresh and after finish keep earlier numbers, read count, and Read-age', async () => {
    const minsAgo = (m: number) => new Date(Date.now() - (m * 60_000 + 30_000)).toISOString()
    const t3h = minsAgo(3 * 60 + 20)
    const t4h = minsAgo(4 * 60 + 20)
    const t5h = minsAgo(5 * 60 + 20)
    const t6h = minsAgo(6 * 60 + 20)

    bridge.localAccounts = [makeLocalAccount('mac_fail', 'youtube', 'macfail')]
    bridge.localPosts = [
      makeLocalRow({
        id: 1901,
        account: 'mac_fail',
        handle: 'macfail',
        platform: 'youtube',
        title: 'Fail With Time Clip',
        views: 4200,
        views_at: t3h,
        read_at: t3h
      }),
      makeLocalRow({
        id: 1902,
        account: 'mac_fail',
        handle: 'macfail',
        platform: 'youtube',
        title: 'Offline With Time Clip',
        views: 2800,
        views_at: t4h,
        read_at: t4h
      }),
      makeLocalRow({
        id: 1903,
        account: 'mac_fail',
        handle: 'macfail',
        platform: 'youtube',
        title: 'Fail Without Time Clip',
        views: 1000,
        views_at: t5h,
        read_at: t5h
      }),
      makeLocalRow({
        id: 1904,
        account: 'mac_fail',
        handle: 'macfail',
        platform: 'youtube',
        title: 'Offline Without Time Clip',
        views: 500,
        views_at: t6h,
        read_at: t6h
      }),
      makeLocalRow({
        id: 1905,
        account: 'mac_fail',
        handle: 'macfail',
        platform: 'youtube',
        title: 'Unread Fail With Time Clip',
        views: null,
        views_at: null,
        read_at: null
      })
    ]
    bridge.remoteStatus = unconfiguredRemote()

    {
      const { user, section } = await openViewsScreen()
      expect(readTopViewsMetric(section)).toEqual({ value: '8,500', sub: '4 of 5 posts read' })
      expect(readTopEarnedMetric(section).sub).toBe(specReadAgeLine([t3h, t4h, t5h, t6h, null], Date.now()))
      expect(readTopEarnedMetric(section).sub).toBe('Read 3 h ago')

      const nowIso = new Date().toISOString()
      const progressResults: Record<string, ViewsRefreshRowResult> = {
        '1901': {
          status: 'failed',
          views: null,
          likes: null,
          read_at: nowIso,
          offline: false,
          error: 'Page did not load.'
        },
        '1902': {
          status: 'offline',
          views: null,
          likes: null,
          read_at: nowIso,
          offline: true,
          error: null
        },
        '1903': {
          status: 'failed',
          views: null,
          likes: null,
          read_at: null,
          offline: false,
          error: 'Network timeout.'
        },
        '1904': {
          status: 'offline',
          views: null,
          likes: null,
          read_at: null,
          offline: true,
          error: null
        },
        '1905': {
          status: 'failed',
          views: null,
          likes: null,
          read_at: nowIso,
          offline: false,
          error: 'Rate limited.'
        }
      }

      let finishRefresh = false
      const runningState: ViewsRefreshState = {
        ...idleRefreshState(),
        run_id: 'fail-prog-1',
        running: true,
        started_at: nowIso,
        updated_at: nowIso,
        total: 5,
        checked: 5,
        updated: 0,
        failed: 3,
        offline: 2,
        results: progressResults
      }

      bridge.onViewsRefresh = async () => {
        bridge.refreshState = runningState
        return { ok: true, started: true, already_running: false, ...runningState }
      }
      const origImpl = ipc.invoke.getMockImplementation()!
      ipc.invoke.mockImplementation(async (cmd: string, payload?: Record<string, unknown>) => {
        if (cmd === 'bot_app' && payload?.verb === 'views-refresh-status' && bridge.refreshState.run_id === 'fail-prog-1') {
          if (!finishRefresh) return { ok: true, ...runningState }
          bridge.localPosts = [
            makeLocalRow({
              id: 1901,
              account: 'mac_fail',
              handle: 'macfail',
              platform: 'youtube',
              title: 'Fail With Time Clip',
              views: 4200,
              views_at: t3h,
              read_at: nowIso,
              read_error: 'Page did not load.'
            }),
            makeLocalRow({
              id: 1902,
              account: 'mac_fail',
              handle: 'macfail',
              platform: 'youtube',
              title: 'Offline With Time Clip',
              views: 2800,
              views_at: t4h,
              read_at: nowIso,
              offline: true
            }),
            makeLocalRow({
              id: 1903,
              account: 'mac_fail',
              handle: 'macfail',
              platform: 'youtube',
              title: 'Fail Without Time Clip',
              views: 1000,
              views_at: t5h,
              read_at: t5h,
              read_error: 'Network timeout.'
            }),
            makeLocalRow({
              id: 1904,
              account: 'mac_fail',
              handle: 'macfail',
              platform: 'youtube',
              title: 'Offline Without Time Clip',
              views: 500,
              views_at: t6h,
              read_at: t6h,
              offline: true
            }),
            makeLocalRow({
              id: 1905,
              account: 'mac_fail',
              handle: 'macfail',
              platform: 'youtube',
              title: 'Unread Fail With Time Clip',
              views: null,
              views_at: null,
              read_at: nowIso,
              read_error: 'Rate limited.'
            })
          ]
          const done: ViewsRefreshState = {
            ...runningState,
            running: false,
            finished_at: new Date().toISOString()
          }
          bridge.refreshState = done
          return { ok: true, ...done }
        }
        return origImpl(cmd, payload)
      })

      await user.click(within(section).getByRole('button', { name: /^refresh$/i }))

      // WHILE REFRESH IS STILL RUNNING (progress answers applied):
      await waitFor(() => {
        expect(within(section).getByText(/Reading public counts \(5 of 5 checked, 0 updated\)/i)).toBeTruthy()
        expect(findRowByTitle(section, 'Fail With Time Clip').textContent).toContain('Page did not load.')
      })

      expect(readTopViewsMetric(section)).toEqual({ value: '8,500', sub: '4 of 5 posts read' })
      expect(readTopEarnedMetric(section).sub).toBe('Read 3 h ago')
      expect(readTopEarnedMetric(section).sub).not.toBe('Read just now')

      expect(findRowByTitle(section, 'Fail With Time Clip').querySelector('.vw-views-main')?.textContent?.trim()).toBe('4,200')
      expect(findRowByTitle(section, 'Offline With Time Clip').querySelector('.vw-views-main')?.textContent?.trim()).toBe('2,800')
      expect(findRowByTitle(section, 'Offline With Time Clip').textContent).toContain('Taken offline')
      expect(findRowByTitle(section, 'Fail Without Time Clip').querySelector('.vw-views-main')?.textContent?.trim()).toBe('1,000')
      expect(findRowByTitle(section, 'Offline Without Time Clip').querySelector('.vw-views-main')?.textContent?.trim()).toBe('500')
      expect(findRowByTitle(section, 'Offline Without Time Clip').textContent).toContain('Taken offline')
      const unreadMain = findRowByTitle(section, 'Unread Fail With Time Clip').querySelector('.vw-views-main')?.textContent?.trim()
      expect(unreadMain).not.toBe('0')
      expect(unreadMain).toMatch(/^(-|\u2014|unknown)$/i)

      // AFTER FINAL LIST:
      finishRefresh = true
      await waitFor(
        () => {
          const btn = within(section).getByRole('button', { name: /^refresh$/i }) as HTMLButtonElement
          expect(btn.disabled).toBe(false)
          expect(btn.getAttribute('aria-busy')).toBe('false')
        },
        { timeout: 3000 }
      )
      expect(readTopViewsMetric(section)).toEqual({ value: '8,500', sub: '4 of 5 posts read' })
      expect(readTopEarnedMetric(section).sub).toBe('Read 3 h ago')
      expect(readTopEarnedMetric(section).sub).not.toBe('Read just now')
      expect(findRowByTitle(section, 'Fail With Time Clip').querySelector('.vw-views-main')?.textContent?.trim()).toBe('4,200')
      expect(findRowByTitle(section, 'Offline With Time Clip').querySelector('.vw-views-main')?.textContent?.trim()).toBe('2,800')
      expect(findRowByTitle(section, 'Fail Without Time Clip').querySelector('.vw-views-main')?.textContent?.trim()).toBe('1,000')
      expect(findRowByTitle(section, 'Offline Without Time Clip').querySelector('.vw-views-main')?.textContent?.trim()).toBe('500')
    }

    cleanup()
    localStorage.clear()
    installStandInBridge()

    // Subcase B: All posts start unread; during a running Refresh one fails and one is offline WITH fresh read_at ->
    // MUST stay "Not read yet", "Unknown" views, and "0 of 2 posts read"!
    bridge.localAccounts = [makeLocalAccount('mac_u2', 'youtube', 'macu2')]
    bridge.localPosts = [
      makeLocalRow({
        id: 1911,
        account: 'mac_u2',
        handle: 'macu2',
        platform: 'youtube',
        title: 'Unread Fail Fresh Stamp',
        views: null,
        views_at: null,
        read_at: null
      }),
      makeLocalRow({
        id: 1912,
        account: 'mac_u2',
        handle: 'macu2',
        platform: 'youtube',
        title: 'Unread Offline Fresh Stamp',
        views: null,
        views_at: null,
        read_at: null
      })
    ]
    bridge.remoteStatus = unconfiguredRemote()
    {
      const { user, section } = await openViewsScreen()
      expect(readTopViewsMetric(section)).toEqual({ value: 'Unknown', sub: '0 of 2 posts read' })
      expect(readTopEarnedMetric(section).sub).toBe('Not read yet')

      const nowIso = new Date().toISOString()
      const unreadResults: Record<string, ViewsRefreshRowResult> = {
        '1911': {
          status: 'failed',
          views: null,
          likes: null,
          read_at: nowIso,
          offline: false,
          error: 'Blocked temporarily.'
        },
        '1912': {
          status: 'offline',
          views: null,
          likes: null,
          read_at: nowIso,
          offline: true,
          error: null
        }
      }
      const runningUnread: ViewsRefreshState = {
        ...idleRefreshState(),
        run_id: 'fail-unread-1',
        running: true,
        started_at: nowIso,
        updated_at: nowIso,
        total: 2,
        checked: 2,
        updated: 0,
        failed: 1,
        offline: 1,
        results: unreadResults
      }
      bridge.onViewsRefresh = async () => {
        bridge.refreshState = runningUnread
        return { ok: true, started: true, already_running: false, ...runningUnread }
      }

      await user.click(within(section).getByRole('button', { name: /^refresh$/i }))
      await waitFor(() => {
        expect(findRowByTitle(section, 'Unread Fail Fresh Stamp').textContent).toContain('Blocked temporarily.')
        expect(findRowByTitle(section, 'Unread Offline Fresh Stamp').textContent).toContain('Taken offline')
      })

      expect(readTopViewsMetric(section)).toEqual({ value: 'Unknown', sub: '0 of 2 posts read' })
      expect(readTopEarnedMetric(section).sub).toBe('Not read yet')
      expect(readTopEarnedMetric(section).sub).not.toBe('Read just now')
    }
  })
})
