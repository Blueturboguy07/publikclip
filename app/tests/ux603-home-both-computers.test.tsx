// @vitest-environment jsdom
import { useEffect } from 'react'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import Home from '../src/components/Home'
import { fmtAge, fmtCount, fmtUsd, partWords, plural } from '../src/desk/model'
import type { RawPost, RawStatus } from '../src/desk/types'
import { useDesk } from '../src/desk/useDesk'
import type { Account, OtherComputerStatusSuccess } from '../src/accounts/bridge'
import { refreshBotApp, refreshOtherComputer } from '../src/accounts/useBotApp'

const ipc = vi.hoisted(() => ({ invoke: vi.fn() }))
vi.mock('@tauri-apps/api/core', async (original) => ({
  ...await original<typeof import('@tauri-apps/api/core')>(),
  invoke: ipc.invoke,
  isTauri: () => true,
}))

const FIXED_NOW_ISO = '2026-12-28T12:00:00Z'
const FIXED_NOW_MS = Date.parse(FIXED_NOW_ISO)

let deskStatus: RawStatus
let localAccounts: Account[]
let remoteStatus: OtherComputerStatusSuccess
let deskSettled = false

function TestHome() {
  const feed = useDesk()
  useEffect(() => {
    deskSettled = !feed.reading && feed.phase === 'ok'
  }, [feed.reading, feed.phase])
  return <Home feed={feed} go={vi.fn()} canEdit={() => false} onEdit={vi.fn()} />
}

async function waitForSettledMoney(): Promise<HTMLElement> {
  return waitFor(
    () => {
      expect(deskSettled).toBe(true)
      return screen.getByLabelText('Money')
    },
    { timeout: 5_000 },
  )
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
    totals: null,
  }
}

function makeRemote(
  totals: OtherComputerStatusSuccess['totals'],
  posts: Array<Record<string, unknown>> = [
    {
      id: 'rem_post_1',
      url: 'https://www.youtube.com/watch?v=remoteOnly01',
      account: 'rem_yt',
      platform: 'youtube',
      posted_at: '2026-12-28T10:00:00Z',
      state: 'pending',
    },
  ],
): OtherComputerStatusSuccess {
  return {
    ok: true,
    configured: true,
    source: { kind: 'folder', name: 'Studio PC', url: null, branch: null, path: '/tmp/other-computer' },
    computer: 'Studio PC',
    status_time: FIXED_NOW_ISO,
    fetched_at: FIXED_NOW_ISO,
    age_minutes: 0,
    stale: false,
    offline: false,
    refreshed: true,
    refresh_error: null,
    accounts: [],
    posts,
    totals,
  }
}

function makeLocalStatus(
  earnings: RawStatus['earnings'],
  money: RawStatus['money'],
  posts: RawPost[] = [],
): RawStatus {
  return {
    time: FIXED_NOW_ISO,
    loop: { alive: true },
    accounts: [],
    posts,
    earnings,
    money,
  }
}

function sumMaybe(a: number | null | undefined, b: number | null | undefined): number | null {
  const hasA = typeof a === 'number'
  const hasB = typeof b === 'number'
  if (hasA && hasB) return a + b
  if (hasA) return a
  if (hasB) return b
  return null
}

function olderIso(a: string | null | undefined, b: string | null | undefined): string | null {
  const list = [a, b].filter((t): t is string => typeof t === 'string' && !Number.isNaN(Date.parse(t)))
  if (!list.length) return null
  return list.sort((x, y) => Date.parse(x) - Date.parse(y))[0]
}

function dlValue(moneyEl: HTMLElement, label: string): string {
  const dts = Array.from(moneyEl.querySelectorAll('dt'))
  const dt = dts.find((el) => el.textContent?.trim() === label)
  if (!dt) throw new Error(`missing <dt>${label}</dt>`)
  const dd = dt.parentElement?.querySelector('dd')
  if (!dd) throw new Error(`missing <dd> for ${label}`)
  return (dd.textContent ?? '').trim()
}

function dlFoot(moneyEl: HTMLElement, label: string): string | null {
  const dts = Array.from(moneyEl.querySelectorAll('dt'))
  const dt = dts.find((el) => el.textContent?.trim() === label)
  const foot = dt?.parentElement?.querySelector('dd.dk-foot')
  return foot ? (foot.textContent ?? '').trim() : null
}

async function setupWorld(local: RawStatus, other: OtherComputerStatusSuccess) {
  deskStatus = local
  localAccounts = [
    {
      id: 'local_yt',
      platform: 'youtube',
      handle: 'local_chan',
      active: true,
      posting: true,
      state: 'connected',
      state_why: null,
      views: null,
      posts_today: 0,
      daily_cap: 3,
      next_slot_at: null,
      warmup_day: null,
      warmup_days: null,
    } as Account,
  ]
  remoteStatus = other
  deskSettled = false
  localStorage.clear()
  sessionStorage.clear()
  await refreshBotApp()
  await refreshOtherComputer(true)
}

beforeEach(() => {
  vi.spyOn(Date, 'now').mockReturnValue(FIXED_NOW_MS)
  localStorage.clear()
  sessionStorage.clear()
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  vi.stubGlobal('__TAURI_INTERNALS__', {})
  Object.defineProperty(window, '__TAURI_INTERNALS__', { configurable: true, value: {} })
  ipc.invoke.mockReset()
  ipc.invoke.mockImplementation(async (name: string, payload?: { verb?: string }) => {
    if (name === 'desk_read') {
      return { ok: true, status: deskStatus, source: 'local' }
    }
    if (name === 'bot_app') {
      if (payload?.verb === 'status') {
        return {
          ok: true,
          bot: { installed: true, running: true, pid: 1001, posting_on: true },
          llm: 'publik',
          accounts: localAccounts,
          desk: deskStatus,
        }
      }
      if (payload?.verb === 'other-computer-status') return remoteStatus
      if (payload?.verb === 'appeals-list') return { ok: true, items: [] }
      if (payload?.verb === 'marketplaces-get') return { ok: true, marketplaces: [] }
      if (payload?.verb === 'clips-list') return { ok: true, clips: [], ready_count: 0 }
    }
    return { ok: true }
  })
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  Reflect.deleteProperty(window, '__TAURI_INTERNALS__')
})

const optUsd = fc.option(fc.integer({ min: 0, max: 250_000 }).map((cents) => cents / 100), { nil: null })
const optViewsBlock = fc.oneof(
  fc.constant({ views: null as number | null, posts: null as number | null, tracked: null as number | null }),
  fc.integer({ min: 1, max: 500 }).chain((posts) =>
    fc.record({
      views: fc.integer({ min: 0, max: 500_000 }),
      posts: fc.constant(posts),
      tracked: fc.integer({ min: 1, max: posts }),
    }),
  ),
)
const optReadCover = fc.oneof(
  fc.constant({ posts: null as number | null, read: null as number | null }),
  fc.integer({ min: 1, max: 100 }).chain((posts) =>
    fc.record({
      posts: fc.constant(posts),
      read: fc.integer({ min: 0, max: posts }),
    }),
  ),
)
const optTimeAgoMin = fc.option(fc.integer({ min: 2, max: 600 }), { nil: null }).map((m) =>
  m === null ? null : new Date(FIXED_NOW_MS - m * 60_000).toISOString(),
)

describe('UX603 Home counts both computers', () => {
  it('real example: local 0 posts and unknown views + remote 101825 views on 143 of 144 posts and $1.17 paid out', async () => {
    const local = makeLocalStatus(
      { paid_usd: 0, views: null, posts: 0, tracked: 0, last_tracked: null },
      { approved_net_usd: 0, pending_net_usd: 0, synced_at: null },
      [],
    )
    const remote = makeRemote({
      earnings: {
        paid_usd: 1.17,
        est_usd: null,
        views: 101825,
        views_with_warmups: 101825,
        posts: 144,
        tracked: 143,
        last_tracked: '2026-12-28T11:45:00Z',
      },
      money: {
        approved_net_usd: 0,
        approved_posts: 0,
        approved_posts_read: 0,
        pending_net_usd: 0,
        pending_posts: 0,
        pending_posts_read: 0,
        synced_at: '2026-12-28T11:40:00Z',
      },
    })

    await setupWorld(local, remote)
    render(<TestHome />)

    const money = await waitForSettledMoney()
    expect(dlValue(money, 'Paid out')).toBe('$1.17')
    const viewsBtn = money.querySelector('.dk-views-link') as HTMLElement
    expect(viewsBtn).not.toBeNull()
    expect(viewsBtn.textContent).toContain('101,825')
    expect(viewsBtn.textContent).toContain('on 143 of 144 posts')
  })

  it('property (fixed seed): for every pair of local and remote sums, adds known numbers, keeps one-sided known, shows unknown only when both unknown, and picks older read time', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.record({
          localViews: optViewsBlock,
          remoteViews: optViewsBlock,
          localPaid: optUsd,
          remotePaid: optUsd,
          localApproved: optUsd,
          remoteApproved: optUsd,
          localPending: optUsd,
          remotePending: optUsd,
          localAppCover: optReadCover,
          remoteAppCover: optReadCover,
          localPendCover: optReadCover,
          remotePendCover: optReadCover,
          localTrackedAt: optTimeAgoMin,
          remoteTrackedAt: optTimeAgoMin,
          localSyncedAt: optTimeAgoMin,
          remoteSyncedAt: optTimeAgoMin,
        }),
        async (s) => {
          const local = makeLocalStatus(
            {
              paid_usd: s.localPaid,
              views: s.localViews.views,
              views_with_warmups: s.localViews.views,
              posts: s.localViews.posts,
              tracked: s.localViews.tracked,
              last_tracked: s.localTrackedAt,
            },
            {
              approved_net_usd: s.localApproved,
              approved_posts: s.localAppCover.posts,
              approved_posts_read: s.localAppCover.read,
              pending_net_usd: s.localPending,
              pending_posts: s.localPendCover.posts,
              pending_posts_read: s.localPendCover.read,
              synced_at: s.localSyncedAt,
            },
            [
              {
                id: 'local_post_1',
                url: 'https://www.youtube.com/watch?v=localOnly01',
                account: 'local_yt',
                platform: 'youtube',
                posted_at: '2026-12-28T09:00:00Z',
                state: 'pending',
              },
            ],
          )
          const remote = makeRemote({
            earnings: {
              paid_usd: s.remotePaid,
              est_usd: null,
              views: s.remoteViews.views,
              views_with_warmups: s.remoteViews.views,
              posts: s.remoteViews.posts,
              tracked: s.remoteViews.tracked,
              last_tracked: s.remoteTrackedAt,
            },
            money: {
              approved_net_usd: s.remoteApproved,
              approved_posts: s.remoteAppCover.posts,
              approved_posts_read: s.remoteAppCover.read,
              pending_net_usd: s.remotePending,
              pending_posts: s.remotePendCover.posts,
              pending_posts_read: s.remotePendCover.read,
              synced_at: s.remoteSyncedAt,
            },
          })

          await setupWorld(local, remote)
          try {
          render(<TestHome />)

          const money = await waitForSettledMoney()

          const expPaid = sumMaybe(s.localPaid, s.remotePaid)
          const expApproved = sumMaybe(s.localApproved, s.remoteApproved)
          const expPending = sumMaybe(s.localPending, s.remotePending)
          const expViews = sumMaybe(s.localViews.views, s.remoteViews.views)
          const expPosts = sumMaybe(s.localViews.posts, s.remoteViews.posts)
          const expTracked = sumMaybe(s.localViews.tracked, s.remoteViews.tracked)
          const expViewsAt = olderIso(s.localTrackedAt, s.remoteTrackedAt)
          const expSyncedAt = olderIso(s.localSyncedAt, s.remoteSyncedAt)

          expect(dlValue(money, 'Paid out')).toBe(fmtUsd(expPaid))
          expect(dlValue(money, 'Approved')).toBe(fmtUsd(expApproved))
          expect(dlValue(money, 'Pending')).toBe(fmtUsd(expPending))

          const appPosts = sumMaybe(s.localAppCover.posts, s.remoteAppCover.posts)
          const appRead = sumMaybe(s.localAppCover.read, s.remoteAppCover.read)
          const expAppFoot =
            appPosts !== null && appRead !== null && appRead < appPosts
              ? partWords({ read: appRead, posts: appPosts })
              : null
          expect(dlFoot(money, 'Approved')).toBe(expAppFoot)

          const pendPosts = sumMaybe(s.localPendCover.posts, s.remotePendCover.posts)
          const pendRead = sumMaybe(s.localPendCover.read, s.remotePendCover.read)
          const expPendFoot =
            pendPosts !== null && pendRead !== null && pendRead < pendPosts
              ? partWords({ read: pendRead, posts: pendPosts })
              : null
          expect(dlFoot(money, 'Pending')).toBe(expPendFoot)

          const viewsBtn = money.querySelector('.dk-views-link') as HTMLElement
          expect(viewsBtn).not.toBeNull()
          const strongViews = viewsBtn.querySelector('strong')?.textContent?.trim()
          expect(strongViews).toBe(fmtCount(expViews))
          if (expTracked !== null && expPosts !== null) {
            expect(viewsBtn.textContent).toContain(`on ${fmtCount(expTracked)} of ${plural(expPosts, 'post')}`)
          }
          if (expViewsAt === null) {
            expect(viewsBtn.textContent).toContain('Read at an unknown time')
          } else {
            expect(viewsBtn.textContent).toContain(`Read ${fmtAge(expViewsAt, FIXED_NOW_MS)}`)
          }
          if (expSyncedAt === null) {
            expect(viewsBtn.textContent).not.toContain('Marketplaces read')
          } else {
            expect(viewsBtn.textContent).toContain(`Marketplaces read ${fmtAge(expSyncedAt, FIXED_NOW_MS)}`)
          }

          } finally {
            cleanup()
          }
        },
      ),
      { seed: 20261228, numRuns: 25 },
    )
  })

  it('keeps only local sums when the same post is listed by both computers (no double counting)', async () => {
    const sharedPost: RawPost = {
      id: 'shared_1',
      url: 'https://www.youtube.com/watch?v=sharedPost99',
      account: 'local_yt',
      platform: 'youtube',
      posted_at: '2026-12-28T09:00:00Z',
      state: 'pending',
    }
    const local = makeLocalStatus(
      { paid_usd: 12.5, views: 4000, posts: 10, tracked: 10, last_tracked: '2026-12-28T11:50:00Z' },
      { approved_net_usd: 8.0, pending_net_usd: 3.0, synced_at: '2026-12-28T11:50:00Z' },
      [sharedPost],
    )
    const remote = makeRemote(
      {
        earnings: { paid_usd: 12.5, views: 4000, posts: 10, tracked: 10, last_tracked: '2026-12-28T10:00:00Z' },
        money: { approved_net_usd: 8.0, pending_net_usd: 3.0, synced_at: '2026-12-28T10:00:00Z' },
      },
      [
        sharedPost as unknown as Record<string, unknown>,
        {
          id: 'rem_extra',
          url: 'https://www.youtube.com/watch?v=remoteExtra2',
          account: 'rem_yt',
          platform: 'youtube',
          posted_at: '2026-12-28T09:30:00Z',
          state: 'pending',
        },
      ],
    )

    await setupWorld(local, remote)
    render(<TestHome />)

    const money = await waitForSettledMoney()
    expect(dlValue(money, 'Paid out')).toBe('$12.50')
    expect(dlValue(money, 'Approved')).toBe('$8.00')
    expect(dlValue(money, 'Pending')).toBe('$3.00')
    const viewsBtn = money.querySelector('.dk-views-link') as HTMLElement
    expect(viewsBtn.querySelector('strong')?.textContent?.trim()).toBe('4,000')
    expect(viewsBtn.textContent).toContain('on 10 of 10 posts')
    expect(viewsBtn.textContent).toContain(`Read ${fmtAge('2026-12-28T11:50:00Z', FIXED_NOW_MS)}`)
  })

  it('leaves Home unchanged when no other computer is set up or when it sent no totals', async () => {
    const local = makeLocalStatus(
      { paid_usd: 5.25, views: 1234, posts: 4, tracked: 4, last_tracked: '2026-12-28T11:30:00Z' },
      { approved_net_usd: 2.0, pending_net_usd: 1.5, synced_at: '2026-12-28T11:20:00Z' },
      [
        {
          id: 'local_only',
          url: 'https://www.youtube.com/watch?v=localOnly77',
          account: 'local_yt',
          platform: 'youtube',
          posted_at: '2026-12-28T09:00:00Z',
          state: 'pending',
        },
      ],
    )

    // Case 1: unconfigured other computer
    await setupWorld(local, unconfiguredRemote())
    render(<TestHome />)
    let money = await waitForSettledMoney()
    const baselinePaid = dlValue(money, 'Paid out')
    const baselineViews = money.querySelector('.dk-views-link')?.textContent ?? ''
    expect(baselinePaid).toBe('$5.25')
    expect(baselineViews).toContain('1,234')
    cleanup()

    // Case 2: configured other computer, but totals is null
    await setupWorld(local, makeRemote(null))
    render(<TestHome />)
    money = await waitForSettledMoney()
    expect(dlValue(money, 'Paid out')).toBe(baselinePaid)
    expect(money.querySelector('.dk-views-link')?.textContent ?? '').toBe(baselineViews)
  })

  it('counts remote totals even when the other computer sent totals with an empty posts list', async () => {
    const local = makeLocalStatus(
      { paid_usd: 0, views: null, posts: 0, tracked: 0, last_tracked: null },
      { approved_net_usd: 0, pending_net_usd: 0, synced_at: null },
      [],
    )
    const remote = makeRemote(
      {
        earnings: {
          paid_usd: 1.17,
          views: 101825,
          posts: 144,
          tracked: 143,
          last_tracked: '2026-12-28T11:45:00Z',
        },
        money: {
          approved_net_usd: 0,
          pending_net_usd: 0,
          synced_at: '2026-12-28T11:40:00Z',
        },
      },
      [],
    )

    await setupWorld(local, remote)
    render(<TestHome />)

    await waitFor(() => {
      const money = screen.getByLabelText('Money')
      expect(dlValue(money, 'Paid out')).toBe('$1.17')
      const viewsBtn = money.querySelector('.dk-views-link') as HTMLElement
      expect(viewsBtn.textContent).toContain('101,825')
      expect(viewsBtn.textContent).toContain('on 143 of 144 posts')
    })
  })
})
