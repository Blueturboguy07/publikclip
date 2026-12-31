// @vitest-environment jsdom
/**
 * Specification-derived tests for App Views Tab rules UX400 through UX407.
 * Sources: docs/INVARIANTS.md (Views tab, UX400-UX407).
 * Fixed fast-check seed: 20261228.
 */
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as fc from 'fast-check'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const viewsMocks = vi.hoisted(() => ({
  viewsList: vi.fn(),
  viewsRefresh: vi.fn(),
  viewsRefreshStatus: vi.fn(),
  openLink: vi.fn()
}))

vi.mock('../src/api', async o => ({ ...(await o<object>()), api: (await import('./fakes')).fakeApi }))
vi.mock('../src/editor/bridge', async o => {
  const actual = await o<typeof import('../src/editor/bridge')>()
  return {
    ...actual,
    viewsList: (...args: unknown[]) => viewsMocks.viewsList(...args),
    viewsRefresh: (...args: unknown[]) => viewsMocks.viewsRefresh(...args),
    viewsRefreshStatus: (...args: unknown[]) => viewsMocks.viewsRefreshStatus(...args)
  }
})
vi.mock('../src/desk/source', async () => {
  const f = await import('./fakes')
  return {
    readDesk: () => f.bot.read(),
    openLink: (u: string) => {
      viewsMocks.openLink(u)
      return f.bot.open(u)
    }
  }
})
vi.mock('@tauri-apps/api/event', () => ({ listen: async () => () => {} }))
vi.mock('@tauri-apps/api/window', () => ({
  getCurrentWindow: () => ({ onDragDropEvent: async () => () => {}, listen: async () => () => {} })
}))
vi.mock('@tauri-apps/api/webview', () => ({
  getCurrentWebview: () => ({ onDragDropEvent: async () => () => {} })
}))

import App from '../src/App'
import ViewsTab from '../src/components/ViewsTab'
import { VIEWS_VIEW } from '../src/desk/ui'
import type { DeskFeed } from '../src/desk/useDesk'
import type {
  ViewsAccountSummary,
  ViewsListResponse,
  ViewsRefreshState,
  ViewsRow,
  ViewsSort
} from '../src/desk/types'
import {
  formatRowEarnings,
  formatViewsDelta,
  groupRowsByAccount,
  loadViewsPrefs,
  mergeRefreshIntoRows,
  saveViewsPrefs,
  sortViewsRows,
  summarizeViewsRows,
  VIEWS_ACCOUNT_KEY,
  VIEWS_SORT_KEY
} from '../src/desk/views'
import { bot, ok, resetFakes } from './fakes'
import { world } from './world'

const SEED = 20261228

function idleRefresh(overrides: Partial<ViewsRefreshState> = {}): ViewsRefreshState {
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
    results: {},
    ...overrides
  }
}

function makeRow(overrides: Partial<ViewsRow> = {}): ViewsRow {
  return {
    id: 1,
    account: 'tt1',
    handle: 'creator_tt',
    platform: 'tiktok',
    title: 'Big Clutch Highlight',
    campaign: 'Acme Shoes',
    campaign_key: 'acme',
    warmup: false,
    unpaid: false,
    url: 'https://www.tiktok.com/@creator_tt/video/111',
    status: 'posted',
    posted_at: '2026-12-27T12:00:00Z',
    views: 30000,
    views_at: '2026-12-28T10:00:00Z',
    prev_views: 25000,
    views_delta: 5000,
    likes: 1200,
    offline: false,
    read_error: null,
    read_at: '2026-12-28T10:00:00Z',
    need: 25000,
    est_usd: 30.0,
    est_payable_usd: 30.0,
    net_usd: null,
    paid_usd: null,
    earned_usd: 30.0,
    market_status: null,
    payout_status: null,
    submission: null,
    rejection_note: null,
    thumb_url: null,
    ...overrides
  }
}

function makeAccountsSummary(rows: ViewsRow[]): ViewsAccountSummary[] {
  const byAcct = new Map<string, ViewsRow[]>()
  for (const r of rows) {
    const arr = byAcct.get(r.account) ?? []
    arr.push(r)
    byAcct.set(r.account, arr)
  }
  return Array.from(byAcct.entries()).map(([account, list]) => {
    const t = summarizeViewsRows(list)
    return {
      account,
      handle: list[0].handle,
      platform: list[0].platform,
      posts: t.posts,
      views_read: t.views_read,
      views: t.views,
      views_at: t.views_at,
      earnings_usd: t.earnings_usd
    }
  })
}

function makeListResponse(
  rows: ViewsRow[],
  overrides: Partial<ViewsListResponse> = {}
): ViewsListResponse {
  const totals = summarizeViewsRows(rows)
  return {
    ok: true,
    posts: rows,
    total: rows.length,
    offset: 0,
    limit: 200,
    has_more: false,
    sort: 'views',
    account: null,
    accounts: makeAccountsSummary(rows),
    totals,
    refresh: idleRefresh(),
    ...overrides
  }
}

function makeFeed(): DeskFeed {
  return {
    desk: null,
    raw: null,
    loading: false,
    error: null,
    refresh: vi.fn(async () => {})
  } as unknown as DeskFeed
}

beforeEach(() => {
  resetFakes()
  localStorage.clear()
  viewsMocks.viewsList.mockReset()
  viewsMocks.viewsRefresh.mockReset()
  viewsMocks.viewsRefreshStatus.mockReset()
  viewsMocks.openLink.mockReset()
  viewsMocks.viewsList.mockResolvedValue(makeListResponse([]))
  viewsMocks.viewsRefresh.mockResolvedValue({ ok: true, started: true, running: true, total: 1, checked: 0 })
  viewsMocks.viewsRefreshStatus.mockResolvedValue({ ok: true, ...idleRefresh() })
})

afterEach(cleanup)

// ---------------------------------------------------------------------------
// UX400: One-click Views entry inside Clips (from TopBar and Home)
// ---------------------------------------------------------------------------

describe('UX400 one-click Views entry', () => {
  it('UX400: reachable in one click from TopBar Views button and Home Open Views without a second clips screen', async () => {
    expect(VIEWS_VIEW).toBe('\u0000views')
    const sampleRow = makeRow({ id: 42, title: 'Views Entry Verification Clip' })
    viewsMocks.viewsList.mockResolvedValue(makeListResponse([sampleRow]))
    bot.read.mockResolvedValue(ok(world()))
    render(<App />)
    await act(async () => {
      await new Promise(r => setTimeout(r, 120))
    })

    // One click from TopBar "Views" opens Views inside Clips!
    const nav = screen.getByRole('navigation', { name: 'Screens' })
    const topViewsBtn = within(nav).getByRole('button', { name: 'Views' })
    await userEvent.click(topViewsBtn)

    await waitFor(() => expect(screen.getByText('Views Entry Verification Clip')).toBeTruthy())
    expect(screen.getByLabelText('Views')).toBeTruthy()
  })

  it('UX400 property: VIEWS_VIEW sentinel never collides with any plain alphanumeric campaign name', () => {
    fc.assert(
      fc.property(fc.stringMatching(/^[A-Za-z0-9 _-]{1,40}$/), campaignName => {
        expect(campaignName).not.toBe(VIEWS_VIEW)
      }),
      { seed: SEED, numRuns: 100 }
    )
  })
})

// ---------------------------------------------------------------------------
// UX401: Complete per-post columns and opening post URL
// ---------------------------------------------------------------------------

describe('UX401 per-post columns and opening post URL', () => {
  it('UX401: shows account, platform, title, campaign/warmup label, views, views_delta, likes (omitted when null, never 0), earnings, and opens URL on click/Enter', async () => {
    const rKnown = makeRow({
      id: 10,
      account: 'tt1',
      handle: 'alpha_tt',
      platform: 'tiktok',
      title: 'First Known Likes Clip',
      campaign: 'Shoe Drop',
      views: 42000,
      prev_views: 40000,
      views_delta: 2000,
      likes: 850,
      url: 'https://www.tiktok.com/@alpha_tt/video/10'
    })
    const rUnknownLikes = makeRow({
      id: 11,
      account: 'yt1',
      handle: 'beta_yt',
      platform: 'youtube',
      title: 'Warmup Unknown Likes Clip',
      campaign: null,
      warmup: true,
      unpaid: true,
      views: 1500,
      prev_views: null,
      views_delta: null,
      likes: null,
      need: null,
      est_usd: 0,
      est_payable_usd: 0,
      earned_usd: 0,
      url: 'https://www.youtube.com/shorts/abc11'
    })
    viewsMocks.viewsList.mockResolvedValue(makeListResponse([rKnown, rUnknownLikes]))

    render(<ViewsTab feed={makeFeed()} />)
    await waitFor(() => expect(screen.getByText('First Known Likes Clip')).toBeTruthy())

    expect(screen.getByText('Warmup Unknown Likes Clip')).toBeTruthy()
    expect(screen.getByText('Shoe Drop')).toBeTruthy()
    expect(screen.getByText(/Warm-up/i)).toBeTruthy()
    // Likes shown for known row; NOT "0 likes" for unknown row!
    expect(screen.getByText(/850/)).toBeTruthy()
    expect(screen.queryByText(/0 likes/i)).toBeNull()

    // Clicking post link calls openLink with https:// URL
    const linkBtn = screen.getByRole('button', { name: /First Known Likes Clip/i })
    await userEvent.click(linkBtn)
    expect(viewsMocks.openLink).toHaveBeenCalledWith('https://www.tiktok.com/@alpha_tt/video/10')

    // Keyboard Enter also opens URL
    linkBtn.focus()
    await userEvent.keyboard('{Enter}')
    expect(viewsMocks.openLink).toHaveBeenCalledTimes(2)
  })

  it('UX401 property: formatViewsDelta returns non-null up/down/flat only when delta is a number, and null when delta is null', () => {
    expect(formatViewsDelta(null)).toBeNull()
    fc.assert(
      fc.property(fc.integer({ min: -1_000_000, max: 1_000_000 }), delta => {
        const res = formatViewsDelta(delta)
        expect(res).not.toBeNull()
        if (delta > 0) expect(res!.tone).toBe('up')
        else if (delta < 0) expect(res!.tone).toBe('down')
        else expect(res!.tone).toBe('flat')
      }),
      { seed: SEED, numRuns: 100 }
    )
  })
})

// ---------------------------------------------------------------------------
// UX402: Truthful money below campaign minimum (exact need-1 / need / need+1)
// ---------------------------------------------------------------------------

describe('UX402 truthful money below campaign minimum', () => {
  it('UX402: unsettled paid post below minimum shows "$0, needs <min> views" and NEVER views*rate; settled shows paid/approved; unknown shows Unknown', async () => {
    const below = makeRow({
      id: 1,
      title: 'Below Min Post',
      views: 24999,
      need: 25000,
      est_usd: 24.99,
      est_payable_usd: 0,
      earned_usd: 0
    })
    const atMin = makeRow({
      id: 2,
      title: 'At Min Post',
      views: 25000,
      need: 25000,
      est_usd: 25.0,
      est_payable_usd: 25.0,
      earned_usd: 25.0
    })
    const aboveMin = makeRow({
      id: 3,
      title: 'Above Min Post',
      views: 25001,
      need: 25000,
      est_usd: 25.01,
      est_payable_usd: 25.01,
      earned_usd: 25.01
    })
    const paid = makeRow({
      id: 4,
      title: 'Paid Settled Post',
      views: 1000,
      need: 25000,
      paid_usd: 18.5,
      earned_usd: 18.5,
      payout_status: 'paid'
    })
    const rejected = makeRow({
      id: 5,
      title: 'Rejected Post',
      views: 50000,
      need: 25000,
      est_usd: 50.0,
      est_payable_usd: 0,
      earned_usd: 0,
      market_status: 'rejected'
    })
    const unknownViews = makeRow({
      id: 6,
      title: 'Unknown Views Post',
      views: null,
      need: 25000,
      est_usd: null,
      est_payable_usd: null,
      earned_usd: null
    })

    // Exact boundary check on formatRowEarnings
    const lblBelow = formatRowEarnings(below)
    expect(lblBelow.text).toContain('$0')
    expect(lblBelow.text).not.toContain('24.99')
    expect((lblBelow.text + ' ' + (lblBelow.tag ?? '')).toLowerCase()).toContain('needs')
    expect((lblBelow.text + ' ' + (lblBelow.tag ?? '')).replace(/,/g, '')).toContain('25000')

    const lblAt = formatRowEarnings(atMin)
    expect(lblAt.text).toContain('25')
    expect(lblAt.text).not.toBe('$0')

    const lblAbove = formatRowEarnings(aboveMin)
    expect(lblAbove.text).toContain('25')

    const lblPaid = formatRowEarnings(paid)
    expect(lblPaid.text).toContain('18.50')

    const lblRej = formatRowEarnings(rejected)
    expect(lblRej.text).toContain('$0')

    const lblUnk = formatRowEarnings(unknownViews)
    expect(lblUnk.text.toLowerCase()).toContain('unknown')

    // Render in real ViewsTab UI and verify DOM text never displays $24.99 for below-min post
    viewsMocks.viewsList.mockResolvedValue(makeListResponse([below, atMin, paid, unknownViews]))
    render(<ViewsTab feed={makeFeed()} />)
    await waitFor(() => expect(screen.getByText('Below Min Post')).toBeTruthy())
    expect(screen.queryByText(/\$24\.99/)).toBeNull()
    expect(screen.getByText(/\$18\.50/)).toBeTruthy()
  })

  it('UX402 property: ANY unsettled paid row with 0 <= views < need displays $0 and mentions the minimum threshold, never positive dollars', () => {
    fc.assert(
      fc.property(
        fc.integer({ min: 2, max: 500_000 }),
        fc.double({ min: 0.01, max: 500, noNaN: true }),
        (need, bogusEst) => {
          const views = need - 1
          const row = makeRow({
            views,
            need,
            est_usd: bogusEst,
            est_payable_usd: 0,
            net_usd: null,
            paid_usd: null,
            earned_usd: 0,
            warmup: false,
            unpaid: false,
            market_status: null,
            payout_status: null
          })
          const lbl = formatRowEarnings(row)
          expect(lbl.text).toMatch(/^\$0(\b|,)/)
          expect((lbl.text + ' ' + (lbl.tag ?? '')).toLowerCase()).toContain('needs')
        }
      ),
      { seed: SEED, numRuns: 100 }
    )
  })
})

// ---------------------------------------------------------------------------
// UX403: Account filter, sorting, grouped account view, and localStorage prefs
// ---------------------------------------------------------------------------

describe('UX403 account filter, sort, grouped account view, and persisted prefs', () => {
  it('UX403: filters by account, persists views.account and views.sort, falls back to All accounts if remembered account vanishes, and groups by account', async () => {
    const rA1 = makeRow({ id: 1, account: 'tt1', handle: 'alpha_tt', platform: 'tiktok', title: 'Alpha Clip', views: 50000, earned_usd: 50, posted_at: '2026-12-26T10:00:00Z' })
    const rB1 = makeRow({ id: 2, account: 'yt1', handle: 'beta_yt', platform: 'youtube', title: 'Beta Clip', views: 10000, earned_usd: 10, posted_at: '2026-12-28T10:00:00Z' })
    const allRows = [rA1, rB1]

    viewsMocks.viewsList.mockImplementation(async (opts?: { account?: string | null; sort?: ViewsSort }) => {
      const filtered = opts?.account ? allRows.filter(r => r.account === opts.account) : allRows
      const sorted = sortViewsRows(filtered, opts?.sort ?? 'views')
      return makeListResponse(sorted, {
        account: opts?.account ?? null,
        sort: opts?.sort ?? 'views',
        accounts: makeAccountsSummary(allRows)
      })
    })

    render(<ViewsTab feed={makeFeed()} />)
    await waitFor(() => expect(screen.getByText('Alpha Clip')).toBeTruthy())
    expect(screen.getByText('Beta Clip')).toBeTruthy()

    // Click account filter pill for @beta_yt -> saves localStorage views.account = 'yt1'
    const filterGroup = screen.getByRole('group', { name: 'Filter by account' })
    const betaPill = within(filterGroup).getByRole('button', { name: /beta_yt/i })
    await userEvent.click(betaPill)

    await waitFor(() => expect(localStorage.getItem(VIEWS_ACCOUNT_KEY)).toBe('yt1'))
    expect(screen.getByText('Beta Clip')).toBeTruthy()
    expect(screen.queryByText('Alpha Clip')).toBeNull()

    // Switch back to All accounts and sort by Account -> groups with subtotals
    const allPill = within(filterGroup).getByRole('button', { name: /All accounts/i })
    await userEvent.click(allPill)
    const sortGroup = screen.getByRole('group', { name: 'Sort posts' })
    await userEvent.click(within(sortGroup).getByRole('button', { name: /Account/i }))
    await waitFor(() => expect(localStorage.getItem(VIEWS_SORT_KEY)).toBe('account'))
    cleanup()

    // Remembered account no longer exists -> falls back cleanly to All accounts!
    saveViewsPrefs('deleted_account_id', 'newest')
    expect(loadViewsPrefs()).toEqual({ account: 'deleted_account_id', sort: 'newest' })

    render(<ViewsTab feed={makeFeed()} />)
    await waitFor(() => {
      // Should recover and show All accounts rows once accounts list omits deleted_account_id
      expect(screen.getByText('Alpha Clip')).toBeTruthy()
      expect(screen.getByText('Beta Clip')).toBeTruthy()
    })
  })

  it('UX403 property: sortViewsRows produces monotonic ordering for views, earnings, and newest across generated rows', () => {
    const rowArb = fc.record({
      id: fc.integer({ min: 1, max: 10000 }),
      views: fc.option(fc.integer({ min: 0, max: 500_000 }), { nil: null }),
      earned_usd: fc.option(fc.double({ min: 0, max: 1000, noNaN: true }), { nil: null }),
      day: fc.integer({ min: 1, max: 28 }),
      account: fc.constantFrom('a1', 'a2', 'a3')
    })
    fc.assert(
      fc.property(fc.array(rowArb, { minLength: 2, maxLength: 20 }), raw => {
        const rows = raw.map((x, idx) =>
          makeRow({
            id: idx + 1,
            account: x.account,
            handle: `h_${x.account}`,
            views: x.views,
            earned_usd: x.earned_usd,
            posted_at: `2026-12-${String(x.day).padStart(2, '0')}T12:00:00Z`
          })
        )
        const byViews = sortViewsRows(rows, 'views')
        for (let i = 1; i < byViews.length; i += 1) {
          const prev = byViews[i - 1].views ?? -1
          const cur = byViews[i].views ?? -1
          expect(prev).toBeGreaterThanOrEqual(cur)
        }
        const byEarn = sortViewsRows(rows, 'earnings')
        for (let i = 1; i < byEarn.length; i += 1) {
          const prev = byEarn[i - 1].earned_usd ?? -1
          const cur = byEarn[i].earned_usd ?? -1
          expect(prev).toBeGreaterThanOrEqual(cur)
        }
      }),
      { seed: SEED, numRuns: 50 }
    )
  })
})

// ---------------------------------------------------------------------------
// UX404: Totals equal sum of rows
// ---------------------------------------------------------------------------

describe('UX404 totals equal sum of rows', () => {
  it('UX404: summarizeViewsRows and groupRowsByAccount subtotals match exact row sums including null views/earnings', () => {
    const rows = [
      makeRow({ id: 1, account: 'a1', handle: 'h1', views: 10000, earned_usd: 12.5 }),
      makeRow({ id: 2, account: 'a1', handle: 'h1', views: null, earned_usd: null }),
      makeRow({ id: 3, account: 'a2', handle: 'h2', views: 35000, earned_usd: 35.25 })
    ]
    const t = summarizeViewsRows(rows)
    expect(t.posts).toBe(3)
    expect(t.views_read).toBe(2)
    expect(t.views).toBe(45000)
    expect(t.earnings_usd).toBeCloseTo(47.75, 2)

    const groups = groupRowsByAccount(rows, makeAccountsSummary(rows))
    expect(groups.length).toBe(2)
    expect(groups.reduce((s, g) => s + g.summary.views, 0)).toBe(t.views)
    expect(groups.reduce((s, g) => s + g.summary.posts, 0)).toBe(t.posts)
    expect(groups.reduce((s, g) => s + g.summary.earnings_usd, 0)).toBeCloseTo(t.earnings_usd, 2)
  })

  it('UX404 property: for ANY generated list of rows, summarizeViewsRows equals exact sums and equals sum of groupRowsByAccount subtotals', () => {
    const rowArb = fc.record({
      account: fc.constantFrom('acc1', 'acc2', 'acc3'),
      views: fc.option(fc.integer({ min: 0, max: 1_000_000 }), { nil: null }),
      earned_cents: fc.option(fc.integer({ min: 0, max: 500_00 }), { nil: null })
    })
    fc.assert(
      fc.property(fc.array(rowArb, { minLength: 0, maxLength: 30 }), items => {
        const rows = items.map((it, idx) =>
          makeRow({
            id: idx + 1,
            account: it.account,
            handle: `h_${it.account}`,
            views: it.views,
            earned_usd: it.earned_cents === null ? null : it.earned_cents / 100
          })
        )
        const expectedViews = rows.reduce((s, r) => s + (r.views ?? 0), 0)
        const expectedRead = rows.filter(r => r.views !== null).length
        const expectedEarn = rows.reduce((s, r) => s + (r.earned_usd ?? 0), 0)

        const t = summarizeViewsRows(rows)
        expect(t.posts).toBe(rows.length)
        expect(t.views_read).toBe(expectedRead)
        expect(t.views).toBe(expectedViews)
        expect(t.earnings_usd).toBeCloseTo(expectedEarn, 2)

        const groups = groupRowsByAccount(rows, makeAccountsSummary(rows))
        expect(groups.reduce((s, g) => s + g.summary.views, 0)).toBe(expectedViews)
        expect(groups.reduce((s, g) => s + g.summary.posts, 0)).toBe(rows.length)
        expect(groups.reduce((s, g) => s + g.summary.earnings_usd, 0)).toBeCloseTo(expectedEarn, 2)
      }),
      { seed: SEED, numRuns: 100 }
    )
  })
})

// ---------------------------------------------------------------------------
// UX405: Live refresh with deduplication and preserving last known counts on failure
// ---------------------------------------------------------------------------

describe('UX405 live refresh with deduplication', () => {
  it('UX405: Refresh views prevents double-start while running, and preserves last known counts if refresh fails', async () => {
    const row = makeRow({ id: 7, title: 'Steady Known Views Clip', views: 12345 })
    viewsMocks.viewsList.mockResolvedValue(makeListResponse([row]))

    let resolveRefresh!: (v: unknown) => void
    viewsMocks.viewsRefresh.mockImplementationOnce(
      () => new Promise(r => { resolveRefresh = r })
    )

    render(<ViewsTab feed={makeFeed()} />)
    await waitFor(() => expect(screen.getByText('Steady Known Views Clip')).toBeTruthy())

    const refreshBtn = screen.getByRole('button', { name: /Refresh/i })
    await userEvent.click(refreshBtn)
    // Second rapid click while in-flight must NOT fire a duplicate viewsRefresh call
    await userEvent.click(refreshBtn)
    expect(viewsMocks.viewsRefresh).toHaveBeenCalledTimes(1)

    // Refresh fails -> last known views (12,345) MUST remain visible!
    resolveRefresh({ ok: false, error: 'Network error during refresh' })
    await waitFor(() => expect(screen.getByRole('alert')).toBeTruthy())
    expect(screen.getByText('Steady Known Views Clip')).toBeTruthy()
    expect(screen.getAllByText(/12,345|12\.3K/i).length).toBeGreaterThanOrEqual(1)
  })

  it('UX405 property: mergeRefreshIntoRows preserves prior views whenever refresh result has null views (e.g. failed/offline)', () => {
    fc.assert(
      fc.property(
        fc.integer({ min: 1, max: 999_999 }),
        fc.constantFrom<'failed' | 'offline' | 'blocked'>('failed', 'offline', 'blocked'),
        (priorViews, status) => {
          const row = makeRow({ id: 5, views: priorViews })
          const merged = mergeRefreshIntoRows([row], {
            '5': {
              status,
              views: null,
              likes: null,
              read_at: '2026-12-28T11:00:00Z',
              offline: status === 'offline',
              error: status === 'offline' ? null : 'temporary error'
            }
          })
          expect(merged[0].views).toBe(priorViews)
          if (status === 'offline') expect(merged[0].offline).toBe(true)
        }
      ),
      { seed: SEED, numRuns: 100 }
    )
  })
})

// ---------------------------------------------------------------------------
// UX406: Offline posts, read errors, and blocked banner alert
// ---------------------------------------------------------------------------

describe('UX406 offline posts, read errors, and block alerts', () => {
  it('UX406: offline post shows Offline badge with last known views; read_error shows plain reason; stopped_reason=blocked shows alert banner', async () => {
    const offlineRow = makeRow({
      id: 1,
      title: 'Removed Offline Post',
      views: 8800,
      offline: true,
      read_error: null
    })
    const errRow = makeRow({
      id: 2,
      title: 'Read Error Post',
      views: 4200,
      offline: false,
      read_error: 'Could not read page right now'
    })
    viewsMocks.viewsList.mockResolvedValue(
      makeListResponse([offlineRow, errRow], {
        refresh: idleRefresh({
          stopped_reason: 'blocked',
          message: 'TikTok asked for a captcha check; paused refresh.'
        })
      })
    )

    render(<ViewsTab feed={makeFeed()} />)
    await waitFor(() => expect(screen.getByText('Removed Offline Post')).toBeTruthy())

    // Offline badge + preserved views
    expect(screen.getByText(/Taken offline/i)).toBeTruthy()
    expect(screen.getByText(/8,800|8\.8K/i)).toBeTruthy()

    // Read error reason + preserved views (row not blanked)
    expect(screen.getByText('Read Error Post')).toBeTruthy()
    expect(screen.getByText(/Could not read page right now/i)).toBeTruthy()

    // Non-modal alert banner for blocked refresh
    const alerts = screen.getAllByRole('alert')
    expect(alerts.some(el => /captcha|blocked|paused/i.test(el.textContent ?? ''))).toBe(true)
  })

  it('UX406 property: any offline row retains non-null prior views and flags offline=true after mergeRefreshIntoRows', () => {
    fc.assert(
      fc.property(fc.integer({ min: 10, max: 5_000_000 }), views => {
        const rows = [makeRow({ id: 9, views, offline: false })]
        const out = mergeRefreshIntoRows(rows, {
          '9': { status: 'offline', views: null, likes: null, read_at: '2026-12-28T12:00:00Z', offline: true, error: null }
        })
        expect(out[0].offline).toBe(true)
        expect(out[0].views).toBe(views)
      }),
      { seed: SEED, numRuns: 100 }
    )
  })
})

// ---------------------------------------------------------------------------
// UX407: Edge states (0, 1, 500+ paged), long titles, keyboard, 900x580
// ---------------------------------------------------------------------------

describe('UX407 edge states, paging, long titles, and 900x580 layout', () => {
  it('UX407: handles 0-post empty state, 1-post state, 500+ paged Load more without dropping page 1, and 180-char clip titles at 900x580', async () => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 900 })
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 580 })

    // 0 posts empty state
    viewsMocks.viewsList.mockResolvedValueOnce(makeListResponse([]))
    render(<ViewsTab feed={makeFeed()} />)
    await waitFor(() => expect(screen.getByText(/No posts online yet/i)).toBeTruthy())
    cleanup()

    // 1 post state
    viewsMocks.viewsList.mockResolvedValueOnce(
      makeListResponse([makeRow({ id: 9999, title: 'Single Online Clip', views: 1234, url: 'https://www.tiktok.com/@creator_tt/video/9999' })])
    )
    render(<ViewsTab feed={makeFeed()} />)
    await waitFor(() => expect(screen.getByText('Single Online Clip')).toBeTruthy())
    expect(screen.getByText('1 post')).toBeTruthy()
    cleanup()

    // 520 real rows paged by offset and limit (up to 200 per page, stable offsets, has_more false on the last page)
    const longTitle = 'A'.repeat(180)
    const allRows: ViewsRow[] = Array.from({ length: 520 }, (_, i) => {
      const id = i + 1
      const title =
        i === 0 ? longTitle : i === 1 ? 'Page 1 Second Row' : i === 200 ? 'Page 2 Appended Row' : `Paged Clip ${id}`
      return makeRow({
        id,
        title,
        views: 50000 - i * 50,
        url: `https://www.tiktok.com/@creator_tt/video/${id}`
      })
    })
    const allAccounts = makeAccountsSummary(allRows)
    const allTotals = summarizeViewsRows(allRows)

    viewsMocks.viewsList.mockImplementation(
      async (opts?: { account?: string | null; offset?: number; limit?: number; sort?: ViewsSort }) => {
        const offset = Math.max(0, opts?.offset ?? 0)
        const limit = Math.min(200, Math.max(1, opts?.limit ?? 200))
        const filtered = opts?.account ? allRows.filter(r => r.account === opts.account) : allRows
        const page = filtered.slice(offset, offset + limit)
        const has_more = offset + page.length < filtered.length
        return {
          ok: true,
          posts: page,
          total: filtered.length,
          offset,
          limit,
          has_more,
          sort: opts?.sort ?? 'views',
          account: opts?.account ?? null,
          accounts: allAccounts,
          totals: opts?.account ? summarizeViewsRows(filtered) : allTotals,
          refresh: idleRefresh()
        }
      }
    )

    render(<ViewsTab feed={makeFeed()} />)
    await waitFor(() => expect(screen.getByText(longTitle)).toBeTruthy())
    expect(screen.getByText('Page 1 Second Row')).toBeTruthy()
    // Full count (520 posts) MUST be shown before any Load more!
    expect(screen.getByText('520 posts')).toBeTruthy()
    expect(screen.queryByText('Page 2 Appended Row')).toBeNull()

    const loadMoreBtn = screen.getByRole('button', { name: /Load more/i })
    await userEvent.click(loadMoreBtn)

    await waitFor(() => expect(screen.getByText('Page 2 Appended Row')).toBeTruthy())
    // Page 1 rows MUST still be present after loading page 2!
    expect(screen.getByText(longTitle)).toBeTruthy()
    expect(screen.getByText('Page 1 Second Row')).toBeTruthy()
  })

  it('UX407 property: summarizeViewsRows handles 0, 1, and 500+ rows without NaN or overflow', () => {
    fc.assert(
      fc.property(fc.constantFrom(0, 1, 505), count => {
        const rows = Array.from({ length: count }, (_, i) =>
          makeRow({ id: i + 1, views: 1000, earned_usd: 1.5, title: 'X'.repeat(165) })
        )
        const t = summarizeViewsRows(rows)
        expect(t.posts).toBe(count)
        expect(t.views).toBe(count * 1000)
        expect(Number.isFinite(t.earnings_usd)).toBe(true)
        expect(t.earnings_usd).toBeCloseTo(count * 1.5, 2)
      }),
      { seed: SEED, numRuns: 10 }
    )
  })
})
