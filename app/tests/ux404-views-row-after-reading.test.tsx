// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const bridge = vi.hoisted(() => ({
  list: vi.fn(),
  start: vi.fn(),
  status: vi.fn()
}))

vi.mock('../src/editor/bridge', async (original) => ({
  ...(await original<typeof import('../src/editor/bridge')>()),
  viewsList: bridge.list,
  viewsRefresh: bridge.start,
  viewsRefreshStatus: bridge.status
}))
vi.mock('../src/accounts/useBotApp', () => ({ refreshOtherComputer: vi.fn(async () => {}) }))

import ViewsTab from '../src/components/ViewsTab'
import type { ViewsListResponse, ViewsRefreshRowResult, ViewsRefreshState, ViewsRow } from '../src/desk/types'
import type { DeskFeed } from '../src/desk/useDesk'

const now = new Date(2026, 11, 28, 12).getTime()
const hoursAgo = (hours: number) => new Date(now - hours * 3_600_000).toISOString()
const readingTime = hoursAgo(0)
const reason = 'Public page timed out.'
const offlineReason = 'Post was taken offline'

const feed: DeskFeed = {
  status: null,
  desk: null,
  problem: null,
  reading: false,
  now,
  read: vi.fn(),
  phase: 'first',
  readable: false
}

function post(
  id: number,
  title: string,
  handle: 'alpha' | 'beta',
  reading: Pick<ViewsRow, 'views' | 'prev_views' | 'views_delta' | 'likes' | 'comments' |
    'engagement_pct' | 'earned_usd'>,
  age: number,
  extra: Partial<ViewsRow> = {}
): ViewsRow {
  return {
    id,
    title,
    account: handle,
    handle,
    platform: 'youtube',
    campaign: 'Creator Fund',
    campaign_key: 'creator-fund',
    warmup: false,
    unpaid: false,
    url: `https://www.youtube.com/watch?v=views-fixture-${id}`,
    status: 'posted',
    posted_at: hoursAgo(24),
    views_at: hoursAgo(age),
    read_at: hoursAgo(age),
    engagement_likes_only: false,
    min_engagement_pct: 2,
    min_engagement_source: 'campaign',
    engagement_status: 'ok',
    offline: false,
    read_error: null,
    need: 500,
    est_usd: reading.earned_usd,
    est_payable_usd: null,
    net_usd: null,
    paid_usd: null,
    market_status: null,
    payout_status: null,
    submission: null,
    rejection_note: null,
    thumb_url: null,
    ...reading,
    ...extra
  }
}

const rising = post(1, 'Rising clip', 'alpha', {
  views: 1000, prev_views: 900, views_delta: 100, likes: 5, comments: 5, engagement_pct: 1, earned_usd: 0
}, 2, { engagement_status: 'below', est_usd: 12.50 })
const failed = post(2, 'Failing clip', 'alpha', {
  views: 2200, prev_views: 2000, views_delta: 200, likes: 66, comments: 22, engagement_pct: 4, earned_usd: 6.25
}, 3, { read_error: reason })
const offline = post(3, 'Offline clip', 'beta', {
  views: 1800, prev_views: 2000, views_delta: -200, likes: 54, comments: 18, engagement_pct: 4, earned_usd: 4.50
}, 4, { offline: true, read_error: offlineReason })
const hiddenLikes = post(4, 'Hidden likes clip', 'beta', {
  views: 1600, prev_views: 1500, views_delta: 100, likes: 32, comments: 16, engagement_pct: 3, earned_usd: 3.25
}, 5)
const missingComments = post(5, 'Missing comments clip', 'alpha', {
  views: 1400, prev_views: 1300, views_delta: 100, likes: 42, comments: 14, engagement_pct: 4, earned_usd: 2.75
}, 6)
const untouched = post(6, 'Untouched clip', 'beta', {
  views: 3000, prev_views: 2500, views_delta: 500, likes: 90, comments: 30, engagement_pct: 4, earned_usd: 7.50
}, 0, {
  views_at: new Date(now - 4 * 60_000).toISOString(),
  read_at: new Date(now - 4 * 60_000).toISOString()
})
const belowFailing = post(7, 'Low ratio failing clip', 'alpha', {
  views: 1200, prev_views: 1100, views_delta: 100, likes: 12, comments: null, engagement_pct: 1, earned_usd: 0
}, 7, {
  engagement_likes_only: true,
  engagement_status: 'below',
  est_usd: 4.00,
  read_error: reason
})

const risingResult: ViewsRefreshRowResult = {
  status: 'ok', views: 4000, prev_views: 1000, views_delta: 3000, likes: 100, comments: 60,
  read_at: readingTime, offline: false, error: null
}
const hiddenResult: ViewsRefreshRowResult = {
  status: 'ok', views: 2400, prev_views: 1600, views_delta: 800, likes: null, comments: 24,
  read_at: readingTime, offline: false, error: null
}
const commentsResult: ViewsRefreshRowResult = {
  status: 'ok', views: 2800, prev_views: 1400, views_delta: 1400, likes: 28, comments: null,
  read_at: readingTime, offline: false, error: null
}
const failedResult: ViewsRefreshRowResult = {
  status: 'failed', views: 2200, likes: 66, read_at: readingTime, offline: false, error: reason
}
const offlineResult: ViewsRefreshRowResult = {
  status: 'offline', views: 1800, likes: 54, read_at: readingTime, offline: true, error: offlineReason
}
const failedNullResult: ViewsRefreshRowResult = {
  status: 'failed', views: null, likes: null, comments: null, read_at: readingTime, offline: false, error: reason
}
const offlineNullResult: ViewsRefreshRowResult = {
  status: 'offline', views: null, likes: null, comments: null, read_at: readingTime, offline: true, error: offlineReason
}

// Authoritative list fixtures are separate from the progress payloads.
const risingAfter: ViewsRow = {
  ...rising, views: 4000, prev_views: 1000, views_delta: 3000, likes: 100, comments: 60,
  views_at: readingTime, read_at: readingTime, engagement_pct: 4, engagement_status: 'ok', earned_usd: 12.50
}
const hiddenAfter: ViewsRow = {
  ...hiddenLikes, views: 2400, prev_views: 1600, views_delta: 800, likes: null, comments: 24,
  views_at: readingTime, read_at: readingTime, engagement_pct: null, engagement_status: 'unknown'
}
const commentsAfter: ViewsRow = {
  ...missingComments, views: 2800, prev_views: 1400, views_delta: 1400, likes: 28, comments: null,
  views_at: readingTime, read_at: readingTime, engagement_pct: 1, engagement_likes_only: true,
  engagement_status: 'below', earned_usd: 0
}

function list(posts: ViewsRow[]): ViewsListResponse {
  return { ok: true, posts, total: posts.length, offset: 0, has_more: false }
}

function progress(checked: number, total: number, results: ViewsRefreshState['results'], running: boolean) {
  const outcomes = Object.values(results)
  return {
    ok: true, run_id: 'reading', running, checked, total, results: { ...results },
    updated: outcomes.filter((result) => result.status === 'ok').length,
    failed: outcomes.filter((result) => result.status === 'failed').length,
    offline: outcomes.filter((result) => result.status === 'offline').length,
    finished_at: running ? null : readingTime
  }
}

async function openViews(posts: ViewsRow[]) {
  bridge.list.mockReset().mockResolvedValue(list(posts))
  bridge.status.mockReset()
  bridge.start.mockReset()
  await act(async () => { render(<ViewsTab feed={feed} />) })
}

async function start(total: number) {
  bridge.start.mockResolvedValueOnce(progress(0, total, {}, true))
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Refresh' })) })
  expect(screen.getByRole('button', { name: `Refreshing 0/${total}...`, busy: true })).toHaveProperty('disabled', true)
}

async function poll(checked: number, total: number, results: ViewsRefreshState['results'], running = true) {
  bridge.status.mockResolvedValueOnce(progress(checked, total, results, running))
  await act(async () => { await vi.advanceTimersToNextTimerAsync() })
  const name = running ? `Refreshing ${checked}/${total}...` : 'Refresh'
  expect(screen.getByRole('button', { name, busy: running })).toHaveProperty('disabled', running)
}

async function finish(checked: number, results: ViewsRefreshState['results'], posts: ViewsRow[], check: () => void) {
  let reply!: (response: ViewsListResponse) => void
  const pending = new Promise<ViewsListResponse>((resolve) => { reply = resolve })
  bridge.list.mockReturnValueOnce(pending)
  await poll(checked, checked, results, false)
  expect(bridge.list).toHaveBeenCalledTimes(2)
  check()
  await act(async () => { reply(list(posts)) })
  check()
}

// Separate text nodes capture labels sharing one cell, including changes in badges.
function visibleParts(element: HTMLElement) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT)
  const parts: string[] = []
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const text = node.textContent?.trim()
    if (text) parts.push(text)
  }
  return parts
}

interface RowText {
  cells: string[][]
  readTime: string
  ratioHint: string
  ratioTone: 'ok' | 'below' | 'unknown' | 'neutral'
  offline?: boolean
}

function checkRow(title: string, expected: RowText) {
  const row = screen.getByRole('button', { name: title, exact: true }).closest('tr')!
  const cells = within(row).getAllByRole('cell')
  expect.soft(cells.map(visibleParts), title).toEqual(expected.cells)
  expect.soft(within(cells[0]).getByTitle(`${expected.cells[0][0]} (youtube)`), title).toBeTruthy()
  expect.soft(within(cells[3]).queryByTitle(expected.readTime), title).toBeTruthy()
  expect.soft(cells[5].title, title).toBe(expected.ratioHint)
  expect.soft(cells[5].querySelector('.vw-eng-main')?.className, title).toBe(`vw-eng-main vw-eng-${expected.ratioTone}`)
  expect.soft(row.classList.contains('vw-row-offline'), title).toBe(Boolean(expected.offline))
}

const risingBeforeText: RowText = {
  cells: [
    ['@alpha'], ['Rising clip', 'Creator Fund'], ['24 h ago'], ['1,000', '+100', '2 h ago'],
    ['5'], ['1.00%, needs 2%'], ['$0, needs 2% eng.']
  ],
  readTime: 'today 10:00',
  ratioHint: '1.00% engagement is below the 2% minimum (campaign)',
  ratioTone: 'below'
}
const risingAfterText: RowText = {
  cells: [
    ['@alpha'], ['Rising clip', 'Creator Fund'], ['24 h ago'], ['4,000', '+3,000', 'just now'],
    ['100'], ['4.00%'], ['~$12.50', 'Est.']
  ],
  readTime: 'today 12:00',
  ratioHint: '4.00% engagement meets the 2% minimum',
  ratioTone: 'ok'
}
const failedText: RowText = {
  cells: [
    ['@alpha'], ['Failing clip', 'Creator Fund', reason], ['24 h ago'], ['2,200', '+200', '3 h ago'],
    ['66'], ['4.00%'], ['~$6.25', 'Est.']
  ],
  readTime: 'today 09:00',
  ratioHint: '4.00% engagement meets the 2% minimum',
  ratioTone: 'ok'
}
const offlineText: RowText = {
  cells: [
    ['@beta'], ['Offline clip', 'Creator Fund', 'Taken offline', offlineReason], ['24 h ago'], ['1,800', '-200', '4 h ago'],
    ['54'], ['4.00%'], ['~$4.50', 'Est.']
  ],
  readTime: 'today 08:00',
  ratioHint: '4.00% engagement meets the 2% minimum',
  ratioTone: 'ok',
  offline: true
}
const hiddenBeforeText: RowText = {
  cells: [
    ['@beta'], ['Hidden likes clip', 'Creator Fund'], ['24 h ago'], ['1,600', '+100', '5 h ago'],
    ['32'], ['3.00%'], ['~$3.25', 'Est.']
  ],
  readTime: 'today 07:00',
  ratioHint: '3.00% engagement meets the 2% minimum',
  ratioTone: 'ok'
}
const hiddenAfterText: RowText = {
  cells: [
    ['@beta'], ['Hidden likes clip', 'Creator Fund'], ['24 h ago'], ['2,400', '+800', 'just now'],
    ['-'], ['-'], ['~$3.25', 'Est.']
  ],
  readTime: 'today 12:00',
  ratioHint: 'Engagement ratio unknown',
  ratioTone: 'unknown'
}
const commentsBeforeText: RowText = {
  cells: [
    ['@alpha'], ['Missing comments clip', 'Creator Fund'], ['24 h ago'], ['1,400', '+100', '6 h ago'],
    ['42'], ['4.00%'], ['~$2.75', 'Est.']
  ],
  readTime: 'today 06:00',
  ratioHint: '4.00% engagement meets the 2% minimum',
  ratioTone: 'ok'
}
const commentsAfterText: RowText = {
  cells: [
    ['@alpha'], ['Missing comments clip', 'Creator Fund'], ['24 h ago'], ['2,800', '+1,400', 'just now'],
    ['28'], ['1.00%, needs 2%', 'likes only'], ['$0, needs 2% eng.']
  ],
  readTime: 'today 12:00',
  ratioHint: '1.00% engagement is below the 2% minimum (campaign)',
  ratioTone: 'below'
}
const untouchedText: RowText = {
  cells: [
    ['@beta'], ['Untouched clip', 'Creator Fund'], ['24 h ago'], ['3,000', '+500', '4 min ago'],
    ['90'], ['4.00%'], ['~$7.50', 'Est.']
  ],
  readTime: 'today 11:56',
  ratioHint: '4.00% engagement meets the 2% minimum',
  ratioTone: 'ok'
}
const belowFailingText: RowText = {
  cells: [
    ['@alpha'], ['Low ratio failing clip', 'Creator Fund', reason], ['24 h ago'], ['1,200', '+100', '7 h ago'],
    ['12'], ['1.00%, needs 2%', 'likes only'], ['$0, needs 2% eng.']
  ],
  readTime: 'today 05:00',
  ratioHint: '1.00% engagement is below the 2% minimum (campaign)',
  ratioTone: 'below'
}

type TotalsText = [views: string, posts: string, earned: string, readAge: string]

function metrics(...expected: TotalsText) {
  expect.soft(screen.getAllByRole('definition').map((entry) => entry.textContent), 'Views and Earned totals').toEqual(expected)
}

function accountButton(name: string) {
  const buttons = within(screen.getByRole('group', { name: 'Filter by account' })).getAllByRole('button')
  const match = buttons.find((button) => visibleParts(button)[0] === name)
  if (!match) throw new Error(`Account button not found: ${name}`)
  return match
}

function accountTotal(name: string, views: string, earned: string) {
  const button = accountButton(name)
  expect.soft(visibleParts(button), name).toEqual(earned === '$0.00' ? [name, views] : [name, views, `· ${earned}`])
  expect.soft(button.title, name).toBe(`${name}: ${views} views, ${earned}`)
}

function rowOrder(...titles: string[]) {
  expect.soft(within(screen.getByRole('table')).getAllByRole('row').slice(1).map((row) =>
    within(row).queryByRole('button')?.textContent
  )).toEqual(titles)
}

beforeEach(() => {
  localStorage.clear()
  vi.useFakeTimers()
  vi.setSystemTime(now)
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

it('UX404 and UX405: each result updates the whole row, its sort position and its totals during and after Refresh', async () => {
  const posts = [rising, failed, offline, hiddenLikes, missingComments, untouched]
  await openViews(posts)

  function rows(risingText: RowText, hiddenText: RowText, commentsText: RowText) {
    checkRow('Rising clip', risingText)
    checkRow('Failing clip', failedText)
    checkRow('Offline clip', offlineText)
    checkRow('Hidden likes clip', hiddenText)
    checkRow('Missing comments clip', commentsText)
    checkRow('Untouched clip', untouchedText)
  }

  rows(risingBeforeText, hiddenBeforeText, commentsBeforeText)
  rowOrder('Untouched clip', 'Failing clip', 'Offline clip', 'Hidden likes clip', 'Missing comments clip', 'Rising clip')
  metrics('11,000', '6 posts', '$24.25', 'Read 4 min ago')
  accountTotal('alpha', '4,600', '$9.00')
  accountTotal('beta', '6,400', '$15.25')

  await start(6)
  const results: ViewsRefreshState['results'] = { 2: failedResult }
  await poll(1, 6, results)
  rows(risingBeforeText, hiddenBeforeText, commentsBeforeText)
  metrics('11,000', '6 posts', '$24.25', 'Read 4 min ago')
  accountTotal('alpha', '4,600', '$9.00')
  accountTotal('beta', '6,400', '$15.25')

  results[3] = offlineResult
  await poll(2, 6, results)
  rows(risingBeforeText, hiddenBeforeText, commentsBeforeText)
  metrics('11,000', '6 posts', '$24.25', 'Read 4 min ago')
  accountTotal('alpha', '4,600', '$9.00')
  accountTotal('beta', '6,400', '$15.25')

  results[1] = risingResult
  await poll(3, 6, results)
  rows(risingAfterText, hiddenBeforeText, commentsBeforeText)
  rowOrder('Rising clip', 'Untouched clip', 'Failing clip', 'Offline clip', 'Hidden likes clip', 'Missing comments clip')
  metrics('14,000', '6 posts', '$36.75', 'Read just now')
  accountTotal('alpha', '7,600', '$21.50')
  accountTotal('beta', '6,400', '$15.25')

  fireEvent.click(accountButton('alpha'))
  expect(accountButton('alpha').getAttribute('aria-pressed')).toBe('true')
  results[4] = hiddenResult
  await poll(4, 6, results)
  rowOrder('Rising clip', 'Failing clip', 'Missing comments clip')
  checkRow('Rising clip', risingAfterText)
  checkRow('Failing clip', failedText)
  checkRow('Missing comments clip', commentsBeforeText)
  metrics('7,600', '3 posts', '$21.50', 'Read just now')
  accountTotal('alpha', '7,600', '$21.50')
  accountTotal('beta', '7,200', '$15.25')

  fireEvent.click(accountButton('All accounts'))
  rows(risingAfterText, hiddenAfterText, commentsBeforeText)
  metrics('14,800', '6 posts', '$36.75', 'Read just now')
  accountTotal('alpha', '7,600', '$21.50')
  accountTotal('beta', '7,200', '$15.25')

  fireEvent.click(accountButton('alpha'))
  results[5] = commentsResult
  await poll(5, 6, results)
  expect(accountButton('alpha').getAttribute('aria-pressed')).toBe('true')
  rowOrder('Rising clip', 'Missing comments clip', 'Failing clip')
  checkRow('Rising clip', risingAfterText)
  checkRow('Missing comments clip', commentsAfterText)
  checkRow('Failing clip', failedText)
  metrics('9,000', '3 posts', '$18.75', 'Read just now')
  accountTotal('alpha', '9,000', '$18.75')
  accountTotal('beta', '7,200', '$15.25')

  fireEvent.click(accountButton('All accounts'))
  const checkFinal = () => {
    rows(risingAfterText, hiddenAfterText, commentsAfterText)
    rowOrder('Rising clip', 'Untouched clip', 'Missing comments clip', 'Hidden likes clip', 'Failing clip', 'Offline clip')
    metrics('16,200', '6 posts', '$34.00', 'Read just now')
    accountTotal('alpha', '9,000', '$18.75')
    accountTotal('beta', '7,200', '$15.25')
  }
  checkFinal()

  await finish(6, { ...results, 6: {
    status: 'fresh', views: 3000, likes: 90, read_at: untouched.read_at, offline: false, error: null
  } }, [
    risingAfter, { ...failed, read_at: readingTime }, { ...offline, read_at: readingTime },
    hiddenAfter, commentsAfter, untouched
  ], checkFinal)

  const sort = screen.getByRole('group', { name: 'Sort posts' })
  fireEvent.click(within(sort).getByRole('button', { name: 'Earnings' }))
  rowOrder('Rising clip', 'Untouched clip', 'Failing clip', 'Offline clip', 'Hidden likes clip', 'Missing comments clip')

  fireEvent.click(within(sort).getByRole('button', { name: 'Likes' }))
  rowOrder('Rising clip', 'Untouched clip', 'Failing clip', 'Offline clip', 'Missing comments clip', 'Hidden likes clip')

  fireEvent.click(within(sort).getByRole('button', { name: 'Ratio' }))
  rowOrder('Rising clip', 'Untouched clip', 'Failing clip', 'Offline clip', 'Missing comments clip', 'Hidden likes clip')

  fireEvent.click(within(sort).getByRole('button', { name: 'Account' }))
  const groups = within(screen.getByRole('table')).getAllByRole('row').slice(1)
    .filter((row) => !within(row).queryByRole('button'))
  expect(groups.map((row) => within(row).getAllByRole('cell').map(visibleParts))).toEqual([
    [['alpha', '3 posts'], ['9,000'], [], [], ['$18.75']],
    [['beta', '3 posts'], ['7,200'], [], [], ['$15.25']]
  ])
})

it('UX404, UX405 and UX406: failed and offline readings with null views, likes and comments keep every visible part of the row intact', async () => {
  await openViews([failed, offline, belowFailing, untouched])

  const checkAllUnchanged = () => {
    checkRow('Failing clip', failedText)
    checkRow('Offline clip', offlineText)
    checkRow('Low ratio failing clip', belowFailingText)
    checkRow('Untouched clip', untouchedText)
    rowOrder('Untouched clip', 'Failing clip', 'Offline clip', 'Low ratio failing clip')
    metrics('8,200', '4 posts', '$18.25', 'Read 4 min ago')
    accountTotal('alpha', '3,400', '$6.25')
    accountTotal('beta', '4,800', '$12.00')
  }
  checkAllUnchanged()

  await start(3)
  const results: ViewsRefreshState['results'] = { 2: failedNullResult }
  await poll(1, 3, results)
  checkAllUnchanged()

  results[3] = offlineNullResult
  await poll(2, 3, results)
  checkAllUnchanged()

  results[7] = failedNullResult
  await finish(3, results, [
    { ...failed, read_at: readingTime },
    { ...offline, read_at: readingTime },
    { ...belowFailing, read_at: readingTime },
    untouched
  ], checkAllUnchanged)
})

it('UX403 and UX410: active sort order and account filter stay truthful while results arrive and after Refresh finishes', async () => {
  await openViews([rising, hiddenLikes, missingComments, untouched])
  const sort = screen.getByRole('group', { name: 'Sort posts' })

  // Sort by Ratio before Refresh; live results move Rising clip up and Hidden likes clip to the bottom.
  fireEvent.click(within(sort).getByRole('button', { name: 'Ratio' }))
  rowOrder('Untouched clip', 'Missing comments clip', 'Hidden likes clip', 'Rising clip')

  await start(3)
  const results: ViewsRefreshState['results'] = { 4: hiddenResult }
  await poll(1, 3, results)
  rowOrder('Untouched clip', 'Missing comments clip', 'Rising clip', 'Hidden likes clip')
  checkRow('Hidden likes clip', hiddenAfterText)
  checkRow('Untouched clip', untouchedText)

  // Filter to alpha before remaining results arrive and finish Refresh while still filtered.
  fireEvent.click(accountButton('alpha'))
  expect(accountButton('alpha').getAttribute('aria-pressed')).toBe('true')
  rowOrder('Missing comments clip', 'Rising clip')
  metrics('2,400', '2 posts', '$2.75', 'Read 2 h ago')

  results[1] = risingResult
  await poll(2, 3, results)
  expect(accountButton('alpha').getAttribute('aria-pressed')).toBe('true')
  rowOrder('Rising clip', 'Missing comments clip')
  checkRow('Rising clip', risingAfterText)
  checkRow('Missing comments clip', commentsBeforeText)
  metrics('5,400', '2 posts', '$15.25', 'Read just now')
  accountTotal('alpha', '5,400', '$15.25')
  accountTotal('beta', '5,400', '$10.75')

  results[5] = commentsResult
  const checkFilteredFinal = () => {
    expect(accountButton('alpha').getAttribute('aria-pressed')).toBe('true')
    rowOrder('Rising clip', 'Missing comments clip')
    checkRow('Rising clip', risingAfterText)
    checkRow('Missing comments clip', commentsAfterText)
    metrics('6,800', '2 posts', '$12.50', 'Read just now')
    accountTotal('alpha', '6,800', '$12.50')
    accountTotal('beta', '5,400', '$10.75')
  }
  await finish(3, results, [risingAfter, hiddenAfter, commentsAfter, untouched], checkFilteredFinal)

  fireEvent.click(accountButton('All accounts'))
  rowOrder('Rising clip', 'Untouched clip', 'Missing comments clip', 'Hidden likes clip')
  metrics('12,200', '4 posts', '$23.25', 'Read just now')
})

function withError(expected: RowText): RowText {
  const cells = [...expected.cells]
  cells[1] = ['Rising clip', 'Creator Fund', reason]
  return { ...expected, cells }
}

it.each(['failed then ok', 'ok then failed', 'ok then failed with null counts'] as const)(
  'UX405: two progress results for one post, %s, keep the latest successful reading',
  async (sequence) => {
    await openViews([rising, untouched])
    await start(2)
    const failsFirst = sequence === 'failed then ok'
    const noReading: ViewsRefreshRowResult = sequence === 'ok then failed with null counts'
      ? failedNullResult
      : {
          status: 'failed', views: failsFirst ? 1000 : 4000, likes: failsFirst ? 5 : 100,
          read_at: readingTime, offline: false, error: reason
        }
    const checkTotals = (hasReading: boolean) => {
      if (hasReading) {
        metrics('7,000', '2 posts', '$20.00', 'Read just now')
        accountTotal('alpha', '4,000', '$12.50')
        rowOrder('Rising clip', 'Untouched clip')
      } else {
        metrics('4,000', '2 posts', '$7.50', 'Read 4 min ago')
        accountTotal('alpha', '1,000', '$0.00')
        rowOrder('Untouched clip', 'Rising clip')
      }
      checkRow('Untouched clip', untouchedText)
      accountTotal('beta', '3,000', '$7.50')
    }

    await poll(1, 2, { 1: failsFirst ? noReading : risingResult })
    checkRow('Rising clip', failsFirst ? withError(risingBeforeText) : risingAfterText)
    checkTotals(!failsFirst)

    const lastResult = { 1: failsFirst ? risingResult : noReading }
    await poll(2, 2, lastResult)
    const checkLatest = () => {
      checkRow('Rising clip', failsFirst ? risingAfterText : withError(risingAfterText))
      checkTotals(true)
    }
    checkLatest()
    await finish(2, lastResult, [{ ...risingAfter, read_error: failsFirst ? null : reason }, untouched], checkLatest)
  }
)

it('UX404 generated: live totals and account pills sum the displayed readings and earnings across all result kinds', async () => {
  const count = new Intl.NumberFormat('en-US')
  await fc.assert(fc.asyncProperty(
    fc.constantFrom('ok', 'ok-hidden-likes', 'ok-missing-comments', 'failed-null', 'offline-null'),
    fc.integer({ min: 11, max: 150 }),
    fc.constantFrom(1, 2, 3, 4),
    async (kind, hundreds, percent) => {
      try {
        const views = hundreds * 100
        if (kind === 'failed-null' || kind === 'offline-null') {
          const isOffline = kind === 'offline-null'
          const below = percent < 2
          const likes = hundreds * percent - 5
          const earned = below ? 0 : 6.25
          const row = post(isOffline ? 3 : 2, isOffline ? 'Offline clip' : 'Failing clip', isOffline ? 'beta' : 'alpha', {
            views, prev_views: views - 100, views_delta: 100, likes, comments: 5,
            engagement_pct: percent, earned_usd: earned
          }, isOffline ? 4 : 3, {
            engagement_status: below ? 'below' : 'ok',
            est_usd: 6.25,
            offline: isOffline,
            read_error: isOffline ? offlineReason : reason
          })
          const expectedRow: RowText = {
            cells: [
              [isOffline ? '@beta' : '@alpha'],
              isOffline
                ? ['Offline clip', 'Creator Fund', 'Taken offline', offlineReason]
                : ['Failing clip', 'Creator Fund', reason],
              ['24 h ago'],
              [count.format(views), '+100', isOffline ? '4 h ago' : '3 h ago'],
              [count.format(likes)],
              [below ? '1.00%, needs 2%' : `${percent}.00%`],
              below ? ['$0, needs 2% eng.'] : ['~$6.25', 'Est.']
            ],
            readTime: isOffline ? 'today 08:00' : 'today 09:00',
            ratioHint: below
              ? '1.00% engagement is below the 2% minimum (campaign)'
              : `${percent}.00% engagement meets the 2% minimum`,
            ratioTone: below ? 'below' : 'ok',
            offline: isOffline
          }
          const checkUnchanged = () => {
            checkRow(row.title!, expectedRow)
            checkRow('Untouched clip', untouchedText)
            metrics(count.format(3000 + views), '2 posts', below ? '$7.50' : '$13.75', 'Read 4 min ago')
            if (isOffline) {
              accountTotal('beta', count.format(3000 + views), below ? '$7.50' : '$13.75')
            } else {
              accountTotal('alpha', count.format(views), below ? '$0.00' : '$6.25')
              accountTotal('beta', '3,000', '$7.50')
            }
          }
          await openViews([row, untouched])
          await start(1)
          const res = { [row.id]: isOffline ? offlineNullResult : failedNullResult }
          await finish(1, res, [{ ...row, read_at: readingTime }, untouched], checkUnchanged)
          return
        }

        const delta = views - 1000
        const likes = kind === 'ok-hidden-likes'
          ? null
          : kind === 'ok-missing-comments'
            ? hundreds * percent
            : hundreds * percent - 5
        const comments = kind === 'ok-missing-comments' ? null : 5
        const below = kind !== 'ok-hidden-likes' && percent < 2
        const expectedRow: RowText = {
          cells: [
            ['@alpha'], ['Rising clip', 'Creator Fund'], ['24 h ago'],
            [count.format(views), `+${count.format(delta)}`, 'just now'],
            [likes === null ? '-' : count.format(likes)],
            kind === 'ok-hidden-likes'
              ? ['-']
              : kind === 'ok-missing-comments'
                ? [below ? '1.00%, needs 2%' : `${percent}.00%`, 'likes only']
                : [below ? '1.00%, needs 2%' : `${percent}.00%`],
            below ? ['$0, needs 2% eng.'] : ['~$12.50', 'Est.']
          ],
          readTime: 'today 12:00',
          ratioHint: kind === 'ok-hidden-likes'
            ? 'Engagement ratio unknown'
            : below
              ? '1.00% engagement is below the 2% minimum (campaign)'
              : `${percent}.00% engagement meets the 2% minimum${kind === 'ok-missing-comments' ? ' (likes only)' : ''}`,
          ratioTone: kind === 'ok-hidden-likes' ? 'unknown' : below ? 'below' : 'ok'
        }
        const checkUpdated = () => {
          checkRow('Rising clip', expectedRow)
          checkRow('Untouched clip', untouchedText)
          metrics(count.format(3000 + views), '2 posts', below ? '$7.50' : '$20.00', 'Read just now')
          accountTotal('alpha', count.format(views), below ? '$0.00' : '$12.50')
          accountTotal('beta', '3,000', '$7.50')
        }
        await openViews([rising, untouched])
        await start(1)
        const res = { 1: {
          status: 'ok' as const, views, prev_views: 1000, views_delta: delta, likes, comments,
          read_at: readingTime, offline: false, error: null
        } }
        const reloaded: ViewsRow = {
          ...rising,
          views, prev_views: 1000, views_delta: delta, likes, comments,
          views_at: readingTime, read_at: readingTime,
          engagement_pct: kind === 'ok-hidden-likes' ? null : percent,
          engagement_likes_only: kind === 'ok-missing-comments',
          engagement_status: kind === 'ok-hidden-likes' ? 'unknown' : below ? 'below' : 'ok',
          earned_usd: below ? 0 : 12.50
        }
        await finish(1, res, [reloaded, untouched], checkUpdated)
      } finally {
        cleanup()
        localStorage.clear()
      }
    }
  ), { seed: 20261229, numRuns: 25 })
})
