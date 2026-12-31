// @vitest-environment jsdom
// RL2: a time stamp inside the bot's read error text is shown in Views as a
// normal date in the reader's zone, never as an ISO stamp.
import { act, cleanup, render } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import type { ViewsRow } from '../src/desk/types'
import type { DeskFeed } from '../src/desk/useDesk'

const bridge = vi.hoisted(() => ({ list: vi.fn() }))

vi.mock('../src/editor/bridge', async (original) => ({
  ...(await original<typeof import('../src/editor/bridge')>()),
  viewsList: bridge.list
}))
vi.mock('../src/accounts/useBotApp', () => ({ refreshOtherComputer: vi.fn(async () => {}) }))

const zoneBefore = process.env.TZ
afterAll(() => {
  if (zoneBefore === undefined) delete process.env.TZ
  else process.env.TZ = zoneBefore
})
afterEach(cleanup)
beforeAll(() => { localStorage.clear() })

const feed: DeskFeed = {
  status: null,
  desk: null,
  problem: null,
  reading: false,
  now: Date.UTC(2026, 11, 30, 18),
  read: vi.fn(),
  phase: 'first',
  readable: false
}

function row(readError: string, offline: boolean): ViewsRow {
  return {
    id: 1,
    title: 'Gone clip',
    account: 'alpha',
    handle: 'alpha',
    platform: 'youtube',
    campaign: 'Creator Fund',
    campaign_key: 'creator-fund',
    warmup: false,
    unpaid: false,
    url: 'https://www.youtube.com/watch?v=rl2-fixture',
    status: 'posted',
    posted_at: '2026-01-02T12:00:00+00:00',
    views: 2200,
    prev_views: 2000,
    views_delta: 200,
    likes: 66,
    comments: 22,
    engagement_pct: 4,
    earned_usd: 6.25,
    views_at: '2026-12-30T15:00:00+00:00',
    read_at: '2026-12-30T15:00:00+00:00',
    engagement_likes_only: false,
    min_engagement_pct: 2,
    min_engagement_source: 'campaign',
    engagement_status: 'ok',
    offline,
    read_error: readError,
    need: 500,
    est_usd: 6.25,
    est_payable_usd: null,
    net_usd: null,
    paid_usd: null,
    market_status: null,
    payout_status: null,
    submission: null,
    rejection_note: null,
    thumb_url: null
  }
}

async function shown(zone: string, readError: string, offline = false): Promise<string> {
  cleanup()
  process.env.TZ = zone
  vi.resetModules()
  const { default: ViewsTab } = await import('../src/components/ViewsTab')
  bridge.list.mockReset().mockResolvedValue({ ok: true, posts: [row(readError, offline)], total: 1, offset: 0, has_more: false })
  await act(async () => { render(<ViewsTab feed={feed} />) })
  await act(async () => { await new Promise((r) => setTimeout(r, 0)) })
  expect(document.body.textContent).toContain('Gone clip')
  // Everything a person can read: the text, and what a pointer or a screen reader gives.
  const extra = [...document.querySelectorAll('[title],[aria-label],[alt]')].flatMap((el) =>
    ['title', 'aria-label', 'alt'].map((name) => el.getAttribute(name) ?? ''))
  return [document.body.textContent ?? '', ...extra].join('\n')
}

const ISO = /\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/

const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
  'September', 'October', 'November', 'December']

// Any usual written form of the day the stamp falls on in the reader's zone.
function normalDate(stamp: string, zone: string): RegExp {
  const parts = new Intl.DateTimeFormat('en-US', { timeZone: zone, year: 'numeric', month: 'numeric', day: 'numeric' })
    .formatToParts(new Date(stamp.replace(/(\.\d{3})\d+/, '$1')))
  const part = (type: string) => Number(parts.find((p) => p.type === type)!.value)
  const month = part('month')
  const day = part('day')
  const name = `(?:${MONTHS[month - 1]}|${MONTHS[month - 1].slice(0, 3)}\\.?)`
  return new RegExp(`${name} 0?${day}(?!\\d)|(?<!\\d)0?${day} ${name}|(?<!\\d)0?${month}/0?${day}(?!\\d)`)
}

// What stands where the stamp stood.
function inBrackets(text: string): string {
  const found = /Video unavailable \(first seen gone ([^)]*)\)/.exec(text)
  expect(found, `the error text is shown: ${text.slice(0, 600)}`).toBeTruthy()
  return found![1]
}

const message = (stamp: string) => `Video unavailable (first seen gone ${stamp})`

describe('RL2 time stamps in the read error', () => {
  const STAMP = '2026-03-15T02:30:36+00:00'

  it.each([
    ['America/Chicago', STAMP],
    ['Asia/Tokyo', STAMP],
    ['Pacific/Kiritimati', '2026-03-15T20:00:00+00:00'],
    ['America/Chicago', '2026-12-30T04:19:36+00:00']
  ])('RL2 in %s %s is a normal local date', async (zone, stamp) => {
    for (const offline of [false, true]) {
      const text = await shown(zone, message(stamp), offline)
      expect(text).not.toMatch(ISO)
      expect(inBrackets(text)).toMatch(normalDate(stamp, zone))
    }
  })

  it.each([
    '2026-03-15T02:30:36Z',
    '2026-03-15T02:30:36.123456+00:00',
    '2026-03-15T08:00:36+05:30'
  ])('RL2 the form %s is read too', async (stamp) => {
    const text = await shown('America/Chicago', message(stamp))
    expect(text).not.toMatch(ISO)
    expect(inBrackets(text)).toMatch(normalDate(stamp, 'America/Chicago'))
  })

  it('RL2 every stamp in one error is turned into a date', async () => {
    const text = await shown('America/Chicago',
      'Video unavailable (first seen gone 2026-03-15T02:30:36+00:00); last read 2026-05-20T18:00:00+00:00.')
    expect(text).not.toMatch(ISO)
    expect(text).toMatch(normalDate('2026-03-15T02:30:36+00:00', 'America/Chicago'))
    expect(text).toMatch(normalDate('2026-05-20T18:00:00+00:00', 'America/Chicago'))
  })

  it('RL2 an error without a stamp is shown as it is', async () => {
    const plain = 'Public page timed out after 3 tries (code 504).'
    expect(await shown('Asia/Tokyo', plain)).toContain(plain)
  })

  it('RL2 property: any stamp, any zone', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.date({ min: new Date('2024-01-01T00:00:00Z'), max: new Date('2026-11-30T00:00:00Z'), noInvalidDate: true }),
        fc.constantFrom('UTC', 'America/Chicago', 'America/Los_Angeles', 'Asia/Tokyo', 'Asia/Kolkata', 'Australia/Adelaide'),
        fc.constantFrom('+00:00', 'Z', '.654321+00:00'),
        async (date, zone, tail) => {
          const stamp = date.toISOString().slice(0, 19) + tail
          const text = await shown(zone, message(stamp))
          expect(text).not.toMatch(ISO)
          expect(inBrackets(text)).toMatch(normalDate(stamp, zone))
        }
      ),
      { seed: 20261230, numRuns: 40 }
    )
  }, 90_000)
})
