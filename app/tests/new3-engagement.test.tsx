// @vitest-environment jsdom
/**
 * Specification-derived tests for App Minimum Engagement rules UX408 through UX411
 * (defined in docs/INVARIANTS.md).
 * Fixed fast-check seed: 20261228.
 */
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as fc from 'fast-check'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const viewsMocks = vi.hoisted(() => ({
  viewsList: vi.fn(),
  viewsRefresh: vi.fn(),
  viewsRefreshStatus: vi.fn()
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
  return { readDesk: () => f.bot.read(), openLink: (u: string) => f.bot.open(u) }
})
vi.mock('@tauri-apps/api/event', () => ({ listen: async () => () => {} }))
vi.mock('@tauri-apps/api/window', () => ({
  getCurrentWindow: () => ({ onDragDropEvent: async () => () => {}, listen: async () => () => {} })
}))
vi.mock('@tauri-apps/api/webview', () => ({
  getCurrentWebview: () => ({ onDragDropEvent: async () => () => {} })
}))

import ViewsTab from '../src/components/ViewsTab'
import type {
  ViewsAccountSummary,
  ViewsListResponse,
  ViewsRefreshState,
  ViewsRow,
  ViewsSort
} from '../src/desk/types'
import type { DeskFeed } from '../src/desk/useDesk'
import {
  computeEngagement,
  fallbackViewsFromStatus,
  formatEngagement,
  formatRowEarnings,
  groupRowsByAccount,
  loadViewsPrefs,
  mergeRefreshIntoRows,
  sortViewsRows,
  summarizeViewsRows,
  VIEWS_SORT_KEY
} from '../src/desk/views'
import { resetFakes } from './fakes'

const SEED = 20261228

function idleRefresh(): ViewsRefreshState {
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

function makeRow(overrides: Partial<ViewsRow> = {}): ViewsRow {
  const views = overrides.views !== undefined ? overrides.views : 20000
  const likes = overrides.likes !== undefined ? overrides.likes : 200
  const comments = overrides.comments !== undefined ? overrides.comments : null
  const minEng = overrides.min_engagement_pct !== undefined ? overrides.min_engagement_pct : null
  const comp = computeEngagement(views, likes, comments, minEng)
  return {
    id: 1,
    account: 'yt1',
    handle: 'creator_yt',
    platform: 'youtube',
    title: 'Sample Engagement Clip',
    campaign: 'Acme Drop',
    campaign_key: 'acme',
    warmup: false,
    unpaid: false,
    url: 'https://www.youtube.com/shorts/sample1',
    status: 'posted',
    posted_at: '2026-12-27T12:00:00Z',
    views,
    views_at: '2026-12-28T10:00:00Z',
    prev_views: null,
    views_delta: null,
    likes,
    comments,
    engagement_pct: overrides.engagement_pct !== undefined ? overrides.engagement_pct : comp.engagement_pct,
    engagement_likes_only:
      overrides.engagement_likes_only !== undefined ? overrides.engagement_likes_only : comp.engagement_likes_only,
    min_engagement_pct: minEng,
    min_engagement_source: overrides.min_engagement_source !== undefined ? overrides.min_engagement_source : null,
    engagement_status: overrides.engagement_status !== undefined ? overrides.engagement_status : comp.engagement_status,
    offline: false,
    read_error: null,
    read_at: '2026-12-28T10:00:00Z',
    need: 1000,
    est_usd: 40.0,
    est_payable_usd: comp.engagement_status === 'below' ? 0 : 40.0,
    net_usd: null,
    paid_usd: null,
    earned_usd: comp.engagement_status === 'below' ? 0 : 40.0,
    market_status: null,
    payout_status: null,
    submission: 'submitted',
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

function makeListResponse(rows: ViewsRow[], overrides: Partial<ViewsListResponse> = {}): ViewsListResponse {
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
    totals: summarizeViewsRows(rows),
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
  viewsMocks.viewsList.mockResolvedValue(makeListResponse([]))
  viewsMocks.viewsRefresh.mockResolvedValue({ ok: true, started: true, running: true })
  viewsMocks.viewsRefreshStatus.mockResolvedValue({ ok: true, ...idleRefresh() })
})

afterEach(cleanup)

// ---------------------------------------------------------------------------
// UX408: Engagement ratio and likes-only disclosure
// ---------------------------------------------------------------------------

describe('UX408 engagement ratio and likes-only disclosure', () => {
  it('UX408: computes canonical ratio, sets likes_only=true when comments is null, renders likes-only note and "-" for unknown likes/zero views', async () => {
    // Unknown likes or zero/null views -> engagement_pct = null, likes_only = false
    for (const [v, l, c] of [
      [null, 10, 2],
      [0, 10, 2],
      [10000, null, null],
      [10000, null, 5]
    ] as const) {
      const r = computeEngagement(v, l, c, 0.75)
      expect(r.engagement_pct).toBeNull()
      expect(r.engagement_likes_only).toBe(false)
      expect(r.engagement_status).toBe('unknown')
    }

    // Comments null -> likes_only = true; comments known -> sums likes+comments and likes_only = false
    const lo = computeEngagement(10000, 75, null, 0.75)
    expect(lo.engagement_pct).toBeCloseTo(0.75, 4)
    expect(lo.engagement_likes_only).toBe(true)
    expect(lo.engagement_status).toBe('ok')

    const full = computeEngagement(10000, 50, 25, 0.75)
    expect(full.engagement_pct).toBeCloseTo(0.75, 4)
    expect(full.engagement_likes_only).toBe(false)
    expect(full.engagement_status).toBe('ok')

    // Render in ViewsTab: likes-only row shows visible "likes only" note; unknown likes row shows "-"
    const rowLikesOnly = makeRow({
      id: 1,
      title: 'Likes Only Clip',
      views: 10000,
      likes: 75,
      comments: null,
      min_engagement_pct: 0.75
    })
    const rowUnknown = makeRow({
      id: 2,
      title: 'Unknown Likes Clip',
      views: 10000,
      likes: null,
      comments: null,
      min_engagement_pct: 0.75
    })
    viewsMocks.viewsList.mockResolvedValue(makeListResponse([rowLikesOnly, rowUnknown]))
    render(<ViewsTab feed={makeFeed()} />)

    await waitFor(() => expect(screen.getByText('Likes Only Clip')).toBeTruthy())
    expect(screen.getByText('likes only')).toBeTruthy()
    expect(screen.getByText('75')).toBeTruthy()
    expect(screen.getAllByText('-').length).toBeGreaterThanOrEqual(1)
  })

  it('UX408 property: computeEngagement matches 100*(likes+comments)/views with likes_only iff comments==null and ratio is known', () => {
    fc.assert(
      fc.property(
        fc.option(fc.integer({ min: 0, max: 1_000_000 }), { nil: null }),
        fc.option(fc.integer({ min: 0, max: 50_000 }), { nil: null }),
        fc.option(fc.integer({ min: 0, max: 20_000 }), { nil: null }),
        (views, likes, comments) => {
          const res = computeEngagement(views, likes, comments, null)
          if (views === null || views === 0 || likes === null) {
            expect(res.engagement_pct).toBeNull()
            expect(res.engagement_likes_only).toBe(false)
          } else if (comments === null) {
            expect(res.engagement_pct).toBeCloseTo(Math.round((100 * likes / views) * 10000) / 10000, 4)
            expect(res.engagement_likes_only).toBe(true)
          } else {
            expect(res.engagement_pct).toBeCloseTo(
              Math.round((100 * (likes + comments) / views) * 10000) / 10000,
              4
            )
            expect(res.engagement_likes_only).toBe(false)
          }
        }
      ),
      { seed: SEED, numRuns: 100 }
    )
  })
})

// ---------------------------------------------------------------------------
// UX409: Below-minimum verbatim wording, exact-at-minimum passes, neutral unknown
// ---------------------------------------------------------------------------

describe('UX409 below-minimum wording, exact-at-minimum pass, and neutral unknown ratio', () => {
  it('UX409: renders exact "<r>%, needs <m>%" and "$0, needs <m>% eng." when below, names linked doc source, passes at exact minimum, and keeps unknown neutral', async () => {
    const docUrl = 'https://docs.google.com/document/d/strict-rules-ux409/edit'
    const rowBelow = makeRow({
      id: 1,
      title: 'Below Engagement Clip',
      views: 10000,
      likes: 14,
      comments: null,
      min_engagement_pct: 0.75,
      min_engagement_source: docUrl,
      need: 1000,
      est_usd: 20.0,
      est_payable_usd: 0,
      earned_usd: 0
    })
    const rowExact = makeRow({
      id: 2,
      title: 'Exact Minimum Clip',
      views: 10000,
      likes: 75,
      comments: null,
      min_engagement_pct: 0.75,
      min_engagement_source: docUrl,
      need: 1000,
      est_usd: 20.0,
      est_payable_usd: 20.0,
      earned_usd: 20.0
    })
    const rowUnknownLikes = makeRow({
      id: 3,
      title: 'Unknown Likes Neutral Clip',
      views: 10000,
      likes: null,
      comments: null,
      min_engagement_pct: 0.75
    })
    const rowZeroViews = makeRow({
      id: 4,
      title: 'Zero Views Neutral Clip',
      views: 0,
      likes: 5,
      comments: null,
      min_engagement_pct: 0.75
    })
    const rowNoMin = makeRow({
      id: 5,
      title: 'No Min Neutral Clip',
      views: 10000,
      likes: 120,
      comments: null,
      min_engagement_pct: null
    })

    // Below minimum: exact wording + linked document source in title + "$0, needs 0.75% eng."
    const engBelow = formatEngagement(rowBelow)
    expect(engBelow.tone).toBe('below')
    expect(engBelow.text).toBe('0.14%, needs 0.75%')
    expect(engBelow.title).toContain(docUrl)
    const earnBelow = formatRowEarnings(rowBelow)
    expect(earnBelow.text).toBe('$0, needs 0.75% eng.')

    // Exact at minimum passes!
    const engExact = formatEngagement(rowExact)
    expect(engExact.tone).toBe('ok')
    expect(engExact.text).not.toContain('needs')
    const earnExact = formatRowEarnings(rowExact)
    expect(earnExact.text).toContain('$20.00')

    // Unknown likes and zero views -> neutral '-' with tone='unknown' (NEVER 'ok', NEVER 'below')
    for (const r of [rowUnknownLikes, rowZeroViews]) {
      const lbl = formatEngagement(r)
      expect(lbl.text).toBe('-')
      expect(lbl.tone).toBe('unknown')
      expect(lbl.tone).not.toBe('ok')
      expect(lbl.tone).not.toBe('below')
    }

    // No minimum stated -> neutral "<r>%" with tone='neutral' (no false pass badge)
    const engNoMin = formatEngagement(rowNoMin)
    expect(engNoMin.tone).toBe('neutral')
    expect(engNoMin.text).toBe('1.20%')

    // DOM verification in ViewsTab
    viewsMocks.viewsList.mockResolvedValue(makeListResponse([rowBelow, rowExact, rowUnknownLikes]))
    render(<ViewsTab feed={makeFeed()} />)
    await waitFor(() => expect(screen.getByText('0.14%, needs 0.75%')).toBeTruthy())
    expect(screen.getByText('$0, needs 0.75% eng.')).toBeTruthy()
  })

  it('UX409 property: unknown likes or zero views ALWAYS render neutral "-" with tone="unknown"; below minimum ALWAYS formats "<r>%, needs <m>%" and "$0, needs <m>% eng."', () => {
    fc.assert(
      fc.property(
        fc.integer({ min: 1000, max: 100_000 }),
        fc.double({ min: 0.5, max: 5.0, noNaN: true }).map(x => Math.round(x * 100) / 100),
        (views, minPct) => {
          // Unknown likes
          const u1 = formatEngagement(makeRow({ views, likes: null, min_engagement_pct: minPct }))
          expect(u1.text).toBe('-')
          expect(u1.tone).toBe('unknown')

          // Zero views
          const u2 = formatEngagement(makeRow({ views: 0, likes: 10, min_engagement_pct: minPct }))
          expect(u2.text).toBe('-')
          expect(u2.tone).toBe('unknown')

          // Below minimum (0 likes on positive views < minPct)
          const bRow = makeRow({
            views,
            likes: 0,
            comments: null,
            min_engagement_pct: minPct,
            need: 100,
            est_usd: 15.0,
            est_payable_usd: 0,
            earned_usd: 0
          })
          const eb = formatEngagement(bRow)
          expect(eb.tone).toBe('below')
          expect(eb.text).toContain('needs')
          expect(eb.text).toContain(`${minPct}%`)
          expect(formatRowEarnings(bRow).text).toBe(`$0, needs ${minPct}% eng.`)
        }
      ),
      { seed: SEED, numRuns: 100 }
    )
  })
})

// ---------------------------------------------------------------------------
// UX410: Engagement and likes sorting (unknown last, localStorage persistence)
// ---------------------------------------------------------------------------

describe('UX410 engagement and likes sorting', () => {
  it('UX410: sorts by likes and engagement with unknown strictly last and persists views.sort in localStorage', async () => {
    const rHighRatio = makeRow({ id: 1, title: 'High Ratio Clip', views: 1000, likes: 50, posted_at: '2026-12-26T10:00:00Z' }) // 5.0%
    const rHighLikes = makeRow({ id: 2, title: 'High Likes Clip', views: 20000, likes: 200, posted_at: '2026-12-25T10:00:00Z' }) // 1.0%
    const rZeroLikes = makeRow({ id: 3, title: 'Zero Likes Clip', views: 5000, likes: 0, posted_at: '2026-12-27T10:00:00Z' }) // 0.0%
    const rUnknown = makeRow({ id: 4, title: 'Unknown Likes Clip', views: 99999, likes: null, posted_at: '2026-12-28T10:00:00Z' }) // null
    const all = [rUnknown, rZeroLikes, rHighRatio, rHighLikes]

    expect(sortViewsRows(all, 'likes').map(r => r.id)).toEqual([2, 1, 3, 4])
    expect(sortViewsRows(all, 'engagement').map(r => r.id)).toEqual([1, 2, 3, 4])

    // Interactive UI sort pills + localStorage['views.sort'] persistence
    viewsMocks.viewsList.mockImplementation(async (opts?: { sort?: ViewsSort }) => {
      const sort = opts?.sort ?? 'views'
      return makeListResponse(sortViewsRows(all, sort), { sort })
    })

    render(<ViewsTab feed={makeFeed()} />)
    await waitFor(() => expect(screen.getByText('High Ratio Clip')).toBeTruthy())

    const sortGroup = screen.getByRole('group', { name: 'Sort posts' })
    await userEvent.click(within(sortGroup).getByRole('button', { name: /Likes/i }))
    await waitFor(() => expect(localStorage.getItem(VIEWS_SORT_KEY)).toBe('likes'))
    expect(loadViewsPrefs().sort).toBe('likes')

    await userEvent.click(within(sortGroup).getByRole('button', { name: /Engagement|Ratio/i }))
    await waitFor(() => expect(localStorage.getItem(VIEWS_SORT_KEY)).toBe('engagement'))
    expect(loadViewsPrefs().sort).toBe('engagement')
  })

  it('UX410 property: sortViewsRows("likes") and sortViewsRows("engagement") always obey UX410 comparator with unknowns last', () => {
    const itemArb = fc.record({
      views: fc.option(fc.integer({ min: 0, max: 100_000 }), { nil: null }),
      likes: fc.option(fc.integer({ min: 0, max: 5_000 }), { nil: null }),
      day: fc.integer({ min: 1, max: 28 })
    })
    fc.assert(
      fc.property(fc.array(itemArb, { minLength: 2, maxLength: 15 }), specs => {
        const rows = specs.map((s, i) =>
          makeRow({
            id: i + 1,
            views: s.views,
            likes: s.likes,
            comments: null,
            posted_at: `2026-12-${String(s.day).padStart(2, '0')}T12:00:00Z`
          })
        )
        const byLikes = sortViewsRows(rows, 'likes')
        for (let i = 1; i < byLikes.length; i += 1) {
          const prev = byLikes[i - 1]
          const cur = byLikes[i]
          if (prev.likes === null) expect(cur.likes).toBeNull()
          else if (cur.likes !== null) expect(prev.likes).toBeGreaterThanOrEqual(cur.likes)
        }

        const byEng = sortViewsRows(rows, 'engagement')
        for (let i = 1; i < byEng.length; i += 1) {
          const prev = byEng[i - 1]
          const cur = byEng[i]
          if (prev.engagement_pct === null) expect(cur.engagement_pct).toBeNull()
          else if (cur.engagement_pct !== null) expect(prev.engagement_pct).toBeGreaterThanOrEqual(cur.engagement_pct)
        }
      }),
      { seed: SEED, numRuns: 100 }
    )
  })
})

// ---------------------------------------------------------------------------
// UX411: Truthful zero total below engagement minimum across every surface
// ---------------------------------------------------------------------------

describe('UX411 truthful zero total below engagement minimum', () => {
  it('UX411: below-minimum posts contribute $0 to per-account totals, grand total, live refresh merge, and status fallback; exact-at-minimum and unknown-likes keep earnings', async () => {
    const rBelow = makeRow({
      id: 1,
      account: 'yt1',
      handle: 'creator_yt',
      title: 'Below Min $0 Clip',
      views: 20000,
      likes: 50,
      min_engagement_pct: 1.0,
      est_usd: 40.0,
      est_payable_usd: 0,
      earned_usd: 0
    })
    const rExact = makeRow({
      id: 2,
      account: 'yt1',
      handle: 'creator_yt',
      title: 'Exact Min $40 Clip',
      views: 20000,
      likes: 200,
      min_engagement_pct: 1.0,
      est_usd: 40.0,
      est_payable_usd: 40.0,
      earned_usd: 40.0
    })
    const rUnknown = makeRow({
      id: 3,
      account: 'tt1',
      handle: 'creator_tt',
      platform: 'tiktok',
      title: 'Unknown Likes $25 Clip',
      views: 12500,
      likes: null,
      min_engagement_pct: 1.0,
      est_usd: 25.0,
      est_payable_usd: 25.0,
      earned_usd: 25.0
    })
    const rows = [rBelow, rExact, rUnknown]

    // Grand total and per-account subtotals MUST exclude rBelow ($0 + $40 + $25 = $65)
    const totals = summarizeViewsRows(rows)
    expect(totals.earnings_usd).toBeCloseTo(65.0, 2)
    const groups = groupRowsByAccount(rows, makeAccountsSummary(rows))
    const ytGroup = groups.find(g => g.summary.account === 'yt1')!
    const ttGroup = groups.find(g => g.summary.account === 'tt1')!
    expect(ytGroup.summary.earnings_usd).toBeCloseTo(40.0, 2)
    expect(ttGroup.summary.earnings_usd).toBeCloseTo(25.0, 2)

    // Live refresh dropping rExact from 200 likes to 100 likes (0.5% < 1.0%) zeroes its earned_usd immediately!
    const merged = mergeRefreshIntoRows([rExact], {
      '2': {
        status: 'ok',
        views: 20000,
        likes: 100,
        comments: null,
        read_at: '2026-12-28T11:30:00Z',
        offline: false,
        error: null
      }
    })
    expect(merged[0].engagement_status).toBe('below')
    expect(merged[0].earned_usd).toBe(0)

    // Status fallback agrees to the penny for below-minimum vs ok post!
    const fallback = fallbackViewsFromStatus({
      posts: [
        {
          id: 1,
          account: 'yt1',
          handle: 'creator_yt',
          platform: 'youtube',
          title: 'Below Min Fallback',
          campaign: 'Acme',
          url: 'https://youtube.com/shorts/fb1',
          status: 'posted',
          posted_at: '2026-12-27T12:00:00Z',
          views: 20000,
          likes: 50,
          min_engagement_pct: 1.0,
          engagement_status: 'below',
          need: 1000,
          est_usd: 40.0,
          est_payable_usd: 0
        },
        {
          id: 2,
          account: 'yt1',
          handle: 'creator_yt',
          platform: 'youtube',
          title: 'Exact Min Fallback',
          campaign: 'Acme',
          url: 'https://youtube.com/shorts/fb2',
          status: 'posted',
          posted_at: '2026-12-27T12:00:00Z',
          views: 20000,
          likes: 200,
          min_engagement_pct: 1.0,
          engagement_status: 'ok',
          need: 1000,
          est_usd: 40.0,
          est_payable_usd: 40.0
        }
      ]
    })
    expect(fallback.totals?.earnings_usd).toBeCloseTo(40.0, 2)

    // Rendered ViewsTab shows $65.00 grand total, NOT $105.00
    viewsMocks.viewsList.mockResolvedValue(makeListResponse(rows))
    render(<ViewsTab feed={makeFeed()} />)
    await waitFor(() => expect(screen.getByText('$65.00')).toBeTruthy())
    expect(screen.queryByText('$105.00')).toBeNull()
  })

  it('UX411 property: mergeRefreshIntoRows ALWAYS sets earned_usd=0 on any unsettled row whose refreshed engagement drops below min_engagement_pct', () => {
    fc.assert(
      fc.property(
        fc.integer({ min: 5000, max: 200_000 }),
        fc.double({ min: 1.0, max: 5.0, noNaN: true }).map(x => Math.round(x * 100) / 100),
        (views, minPct) => {
          const lowLikes = Math.max(0, Math.floor((views * minPct) / 100) - 1)
          const row = makeRow({
            id: 7,
            views,
            likes: views, // initially ok
            min_engagement_pct: minPct,
            est_usd: 50.0,
            est_payable_usd: 50.0,
            earned_usd: 50.0
          })
          const out = mergeRefreshIntoRows([row], {
            '7': {
              status: 'ok',
              views,
              likes: lowLikes,
              comments: null,
              read_at: '2026-12-28T12:00:00Z',
              offline: false,
              error: null
            }
          })
          expect(out[0].engagement_status).toBe('below')
          expect(out[0].earned_usd).toBe(0)
          expect(summarizeViewsRows(out).earnings_usd).toBe(0)
        }
      ),
      { seed: SEED, numRuns: 100 }
    )
  })
})


// ---------------------------------------------------------------------------
// Follow-up coverage: unknown-comments refresh, settled-money protection,
// below-to-above recovery, and all-combinations mergeRefreshIntoRows property
// ---------------------------------------------------------------------------

describe('UX408-UX411 refresh merge edge cases and seeded property suite', () => {
  it('UX408/UX409/UX411: refresh with unknown comment count drops old comment count and marks likes_only', () => {
    const prior = makeRow({
      id: 10,
      views: 10000,
      likes: 50,
      comments: 25,
      min_engagement_pct: 0.75,
      need: 1000,
      est_usd: 20.0,
      est_payable_usd: 20.0,
      earned_usd: 20.0
    })
    expect(prior.engagement_pct).toBeCloseTo(0.75, 4)
    expect(prior.engagement_likes_only).toBe(false)
    expect(prior.engagement_status).toBe('ok')

    // Case 1: explicit comments: null
    const mergedNull = mergeRefreshIntoRows([prior], {
      '10': {
        status: 'ok',
        views: 10000,
        likes: 50,
        comments: null,
        read_at: '2026-12-28T13:00:00Z',
        offline: false,
        error: null
      }
    })
    expect(mergedNull[0].comments).toBeNull()
    expect(mergedNull[0].engagement_pct).toBeCloseTo(0.5, 4)
    expect(mergedNull[0].engagement_likes_only).toBe(true)
    expect(mergedNull[0].engagement_status).toBe('below')
    expect(mergedNull[0].earned_usd).toBe(0)

    // Case 2: omitted comments (undefined) must also NOT reuse prior comments=25
    const mergedOmitted = mergeRefreshIntoRows([prior], {
      '10': {
        status: 'ok',
        views: 10000,
        likes: 50,
        read_at: '2026-12-28T13:05:00Z',
        offline: false,
        error: null
      }
    })
    expect(mergedOmitted[0].comments).toBeNull()
    expect(mergedOmitted[0].engagement_pct).toBeCloseTo(0.5, 4)
    expect(mergedOmitted[0].engagement_likes_only).toBe(true)
    expect(mergedOmitted[0].engagement_status).toBe('below')
    expect(mergedOmitted[0].earned_usd).toBe(0)
  })

  it('UX408/UX409/UX411: refresh with hidden/unread likes drops old likes to null and marks ratio unknown', () => {
    const prior = makeRow({
      id: 11,
      views: 10000,
      likes: 150,
      comments: 10,
      min_engagement_pct: 1.0,
      need: 1000,
      est_usd: 20.0,
      est_payable_usd: 20.0,
      earned_usd: 20.0
    })
    expect(prior.engagement_pct).toBeCloseTo(1.6, 4)
    expect(prior.engagement_status).toBe('ok')

    const merged = mergeRefreshIntoRows([prior], {
      '11': {
        status: 'ok',
        views: 10500,
        likes: null,
        comments: null,
        read_at: '2026-12-28T13:08:00Z',
        offline: false,
        error: null
      }
    })
    expect(merged[0].views).toBe(10500)
    expect(merged[0].likes).toBeNull()
    expect(merged[0].comments).toBeNull()
    expect(merged[0].engagement_pct).toBeNull()
    expect(merged[0].engagement_likes_only).toBe(false)
    expect(merged[0].engagement_status).toBe('unknown')
    const lbl = formatEngagement(merged[0])
    expect(lbl.text).toBe('-')
    expect(lbl.tone).toBe('unknown')
    expect(merged[0].earned_usd).toBeCloseTo(20.0, 2)
  })

  it('UX409/UX411: settled money (approved or paid) is never zeroed when refresh drops views and engagement below minimum', () => {
    const approvedRow = makeRow({
      id: 21,
      views: 20000,
      likes: 500,
      comments: 0,
      need: 10000,
      min_engagement_pct: 2.0,
      market_status: 'approved',
      payout_status: null,
      net_usd: 42.5,
      paid_usd: null,
      est_usd: 40.0,
      est_payable_usd: 40.0,
      earned_usd: 42.5
    })
    const paidRow = makeRow({
      id: 22,
      views: 20000,
      likes: 500,
      comments: 0,
      need: 10000,
      min_engagement_pct: 2.0,
      market_status: 'approved',
      payout_status: 'paid',
      net_usd: 42.5,
      paid_usd: 88.0,
      est_usd: 40.0,
      est_payable_usd: 40.0,
      earned_usd: 88.0
    })

    const drop = {
      status: 'ok' as const,
      views: 4000,
      likes: 10,
      comments: 0,
      read_at: '2026-12-28T13:10:00Z',
      offline: false,
      error: null
    }
    const merged = mergeRefreshIntoRows([approvedRow, paidRow], { '21': drop, '22': drop })

    expect(merged[0].views).toBe(4000)
    expect(merged[0].engagement_status).toBe('below')
    expect(merged[0].earned_usd).toBeCloseTo(42.5, 2)
    expect(formatRowEarnings(merged[0]).text).toContain('$42.50')

    expect(merged[1].views).toBe(4000)
    expect(merged[1].engagement_status).toBe('below')
    expect(merged[1].earned_usd).toBeCloseTo(88.0, 2)
    expect(formatRowEarnings(merged[1]).text).toContain('$88.00')

    expect(summarizeViewsRows(merged).earnings_usd).toBeCloseTo(130.5, 2)
  })

  it('UX409/UX411: row starting below engagement minimum rises above minimum in refresh and recovers earnings', () => {
    const belowRow = makeRow({
      id: 31,
      views: 20000,
      likes: 100,
      comments: 0,
      need: 1000,
      min_engagement_pct: 1.0,
      est_usd: 40.0,
      est_payable_usd: 0,
      earned_usd: 0
    })
    expect(belowRow.engagement_status).toBe('below')
    expect(belowRow.earned_usd).toBe(0)

    const merged = mergeRefreshIntoRows([belowRow], {
      '31': {
        status: 'ok',
        views: 20000,
        likes: 300,
        comments: 0,
        read_at: '2026-12-28T13:15:00Z',
        offline: false,
        error: null
      }
    })
    expect(merged[0].engagement_pct).toBeCloseTo(1.5, 4)
    expect(merged[0].engagement_status).toBe('ok')
    expect(merged[0].earned_usd).toBeCloseTo(40.0, 2)
    expect(summarizeViewsRows(merged).earnings_usd).toBeCloseTo(40.0, 2)
  })

  it('UX408-UX411 property: mergeRefreshIntoRows across all null/known combinations never leaks stale comments, protects settled money, and matches computeEngagement', () => {
    const maybeCount = fc.oneof(fc.constant(null), fc.constant(0), fc.integer({ min: 1, max: 50000 }))
    const maybeCommentsRefresh = fc.oneof(
      fc.constant(undefined),
      fc.constant(null),
      fc.constant(0),
      fc.integer({ min: 1, max: 500 })
    )
    const specArb = fc.record({
      oldViews: maybeCount,
      oldLikes: maybeCount,
      oldComments: maybeCount,
      newViews: maybeCount,
      newLikes: maybeCount,
      newComments: maybeCommentsRefresh,
      status: fc.constantFrom<'ok' | 'fresh' | 'offline' | 'blocked' | 'failed'>('ok', 'fresh', 'offline', 'blocked', 'failed'),
      need: fc.oneof(fc.constant(null), fc.constant(1000)),
      minEng: fc.oneof(fc.constant(null), fc.constant(0.5), fc.constant(2.0)),
      settlement: fc.constantFrom<'pending' | 'approved' | 'paid'>('pending', 'approved', 'paid'),
      estUsd: fc.oneof(fc.constant(null), fc.constant(36.0))
    })

    fc.assert(
      fc.property(specArb, s => {
        const paidUsd = s.settlement === 'paid' ? 75.0 : null
        const netUsd = s.settlement === 'approved' || s.settlement === 'paid' ? 40.0 : null
        const marketStatus = s.settlement === 'pending' ? 'pending' : 'approved'
        const payoutStatus = s.settlement === 'paid' ? 'paid' : null
        const oldComp = computeEngagement(s.oldViews, s.oldLikes, s.oldComments, s.minEng)
        let initEarned: number | null = s.estUsd
        if (paidUsd !== null) initEarned = paidUsd
        else if (netUsd !== null) initEarned = netUsd
        else if (s.oldViews === null) initEarned = null
        else if ((s.need !== null && s.oldViews < s.need) || oldComp.engagement_status === 'below') initEarned = 0

        const row = makeRow({
          id: 99,
          views: s.oldViews,
          likes: s.oldLikes,
          comments: s.oldComments,
          need: s.need,
          min_engagement_pct: s.minEng,
          market_status: marketStatus,
          payout_status: payoutStatus,
          net_usd: netUsd,
          paid_usd: paidUsd,
          est_usd: s.estUsd,
          est_payable_usd: initEarned === null ? null : s.settlement === 'pending' ? initEarned : s.estUsd,
          earned_usd: initEarned
        })

        const refreshObj: {
          status: 'ok' | 'fresh' | 'offline' | 'blocked' | 'failed'
          views: number | null
          likes: number | null
          comments?: number | null
          read_at: string | null
          offline: boolean
          error: string | null
        } = {
          status: s.status,
          views: s.status === 'ok' ? s.newViews : null,
          likes: s.status === 'ok' ? s.newLikes : null,
          read_at: '2026-12-28T14:00:00Z',
          offline: s.status === 'offline',
          error: s.status === 'failed' || s.status === 'blocked' ? 'Read failed' : null
        }
        if (s.newComments !== undefined) {
          refreshObj.comments = s.status === 'ok' ? s.newComments : null
        }

        const out = mergeRefreshIntoRows([row], { '99': refreshObj })[0]

        if (s.status === 'ok') {
          const effViews = s.newViews !== null ? s.newViews : s.oldViews
          const effLikes = s.newLikes
          const effComments = s.newComments !== undefined ? s.newComments : null
          expect(out.views).toBe(effViews)
          expect(out.likes).toBe(effLikes)
          expect(out.comments).toBe(effComments)
          const exp = computeEngagement(effViews, effLikes, effComments, s.minEng)
          expect(out.engagement_pct).toBe(exp.engagement_pct)
          expect(out.engagement_likes_only).toBe(exp.engagement_likes_only)
          expect(out.engagement_status).toBe(exp.engagement_status)

          // Settled money is NEVER zeroed regardless of views or engagement
          if (s.settlement === 'paid') {
            expect(out.earned_usd).toBeCloseTo(75.0, 2)
          } else if (s.settlement === 'approved') {
            expect(out.earned_usd).toBeCloseTo(40.0, 2)
          } else if (exp.engagement_status === 'below') {
            expect(out.earned_usd).toBe(0)
          } else if (
            effViews !== null &&
            (s.need === null || effViews >= s.need) &&
            s.estUsd !== null &&
            s.estUsd > 0 &&
            initEarned === 0 &&
            oldComp.engagement_status === 'below'
          ) {
            expect(out.earned_usd).toBeCloseTo(s.estUsd, 2)
          }
        } else if (s.status === 'offline') {
          expect(out.offline).toBe(true)
          expect(out.views).toBe(s.oldViews)
        } else if (s.status === 'failed' || s.status === 'blocked') {
          expect(out.views).toBe(s.oldViews)
        }
      }),
      { seed: SEED, numRuns: 150 }
    )
  })
})
