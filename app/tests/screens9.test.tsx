// @vitest-environment jsdom
// OS8, OP23 to OP26 and CA11 on the screens: the graph with fewer than two points, one amount per post, rates unrounded, the lines of `errors`.
import { act, cleanup, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as fc from 'fast-check'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/api', async o => ({ ...(await o<object>()), api: (await import('./fakes')).fakeApi }))
vi.mock('../src/desk/source', async () => {
  const f = await import('./fakes')
  return { readDesk: () => f.bot.read(), openLink: (u: string) => f.bot.open(u) }
})
vi.mock('@tauri-apps/api/event', () => ({ listen: async () => () => {} }))

import type { RawStatus } from '../src/desk/types'
import { bot, ok, resetFakes } from './fakes'
import { show } from './harness'
import { world } from './world'
import { cardNames, cards, openDetails } from './cards'

beforeEach(() => { resetFakes(); localStorage.clear() })
afterEach(cleanup)

type Name = 'home' | 'clips' | 'campaigns' | 'research'
const loaded = async (name: Name, s: RawStatus) => {
  cleanup()
  localStorage.clear()
  bot.read.mockResolvedValue(ok(s))
  const r = show(name)
  await screen.findByText(/Bot reported/)
  await act(async () => { await new Promise(res => setTimeout(res, 30)) })
  return r
}
const at = (min: number) => new Date(Date.now() - min * 60_000).toISOString()
const dialog = () => document.querySelector<HTMLDialogElement>('dialog[open]')!
const click = (el: Element) => userEvent.setup().click(el)
const plain = (el: Element = document.body) => {
  const copy = el.cloneNode(true) as HTMLElement
  copy.querySelectorAll('details').forEach(d => d.remove())
  return copy.textContent!
}
const posting = (list: object[], more: object = {}): RawStatus => {
  const posts = list.map((o, i) => ({ id: i + 1, account: 'zz_alpha', platform: 'youtube', title: `Made title ${i + 1}`, posted_at: at(100 + i), ...o }))
  return { ...world(), posts, recent_posts: posts, stored_clips: [], post_plan: [{ account: 'zz_alpha' }], ...more } as RawStatus
}

const noGraph = () => {
  expect(document.body.textContent).not.toContain('Views by posting time')
  expect(document.body.textContent).not.toContain('Views over time')
  expect(screen.queryByRole('group', { name: 'Views by posting time' })).toBeNull()
}

describe('the graph of views by posting time', () => {
  it('OS8 with fewer than two points the whole block is left out, on Home and in Clips', async () => {
    const drawable = { views: 500 }
    const without = [{ views: undefined }, { views: 500, posted_at: undefined }, { views: 500, posted_at: 'soon' }]
    for (const list of [[], ...without.map(p => [p]), [drawable], [drawable, ...without]]) {
      for (const name of ['home', 'clips'] as const) {
        await loaded(name, posting(list))
        noGraph()
      }
    }
  }, 90_000)
  it('OS8 with two points the title and the graph are there', async () => {
    for (const name of ['home', 'clips'] as const) {
      await loaded(name, posting([{ views: 500 }, { views: 900 }]))
      if (name === 'clips') await click(screen.getByText('Views over time'))
      expect(screen.getByRole('group', { name: 'Views by posting time' })).toBeTruthy()
      expect(document.body.textContent).toContain('Views by posting time')
    }
  })
  it('OS8 a real 0 is a known view count and makes a point', async () => {
    await loaded('clips', posting([{ views: 0 }, { views: 0 }]))
    expect(screen.getByRole('group', { name: 'Views by posting time' })).toBeTruthy()
  })
  it('OS8 in Clips the two points are counted over the rows of the chosen state', async () => {
    await loaded('clips', posting([{ views: 500, submission: 'submitted' }, { views: 900, submission: 'rejected' }]))
    expect(screen.getByRole('group', { name: 'Views by posting time' })).toBeTruthy()
    // a rejected post is under the state chip "Problems" (CL9)
    await click(screen.getByRole('button', { name: /^Problems/ }))
    expect(cards()).toHaveLength(1)
    noGraph()
  })
})

/** what Home tile, Clips card and both dialogs say about the one post */
const everywhere = async (post: object) => {
  const seen: string[] = []
  await loaded('home', posting([post]))
  const tile = document.querySelector('.dk-tile')!
  seen.push(tile.textContent!)
  await click(tile)
  seen.push(dialog().textContent!)
  await loaded('clips', posting([post]))
  seen.push(cards()[0].textContent!)
  seen.push((await openDetails(userEvent.setup(), cardNames()[0])).textContent!)
  return seen
}

describe('one amount per post', () => {
  const post = { views: 100, need: 10, est_usd: 3.17, campaign: 'Made Up Show' }
  const noGuess = (text: string) => {
    expect(text).not.toContain('$3.17')
    expect(text).not.toMatch(/estimate/i)
  }
  it('OP25 a settled post shows its known amounts and never an estimate', async () => {
    for (const state of [{ submission: 'approved', net_usd: 7.25 }, { submission: 'paid', net_usd: 7.25 }, { submission: 'submitted', net_usd: 7.25 }, { submission: 'rejected', net_usd: 7.25 }]) {
      const [tile, tileSheet, row, rowSheet] = await everywhere({ ...post, ...state })
      expect(tileSheet).toContain('$7.25')
      expect(tileSheet).toContain('Approved for this post')
      expect(rowSheet).toContain('Approved for this post$7.25')
      expect(rowSheet).not.toContain('Earned')
      for (const text of [tile, tileSheet, row, rowSheet]) noGuess(text)
    }
  }, 90_000)
  it('OP25 an approved amount of a paid post is not called paid money', async () => {
    const [, , , rowSheet] = await everywhere({ ...post, submission: 'paid', net_usd: 7.25 })
    expect(rowSheet).toContain('Approved for this post$7.25')
    expect(rowSheet).not.toContain('Paid$7.25')
  }, 60_000)
  it('OP19 OP25 a paid post with both amounts known shows both', async () => {
    const [, , , rowSheet] = await everywhere({ ...post, submission: 'paid', net_usd: 7.25, paid_usd: 6.5 })
    expect(rowSheet).toContain('Paid$6.50')
    expect(rowSheet).toContain('Approved for this post$7.25')
  }, 60_000)
  it('OP25 settled with neither amount known: no estimate, and the amount is Unknown or left out, never 0', async () => {
    for (const submission of ['approved', 'paid']) {
      const [tile, tileSheet, row, rowSheet] = await everywhere({ ...post, submission })
      for (const text of [tile, tileSheet, row, rowSheet]) noGuess(text)
      expect(tileSheet).toContain('Unknown')
      expect(rowSheet).not.toMatch(/Earned|Paid\$|Paid for this post|Approved for this post|\$0(?![.0-9]*[1-9])/)
    }
  }, 60_000)
  it('OP25 a post that is not settled shows the estimate with "~" and no approved amount, not even a known 0', async () => {
    for (const more of [{}, { net_usd: 0 }]) {
      const [, tileSheet, , rowSheet] = await everywhere({ ...post, submission: 'submitted', ...more })
      for (const text of [tileSheet, rowSheet]) {
        expect(text).toContain('~$3.17')
        expect(text).toContain('Our estimate')
        expect(text).not.toContain('Approved for this post')
      }
    }
  }, 60_000)
  it('OP25 an estimate above 0 below half a cent reads "under $0.01" without "~"; a real 0 never does', async () => {
    await fc.assert(fc.asyncProperty(fc.integer({ min: 1, max: 49 }), async n => {
      const texts = await everywhere({ ...post, submission: 'submitted', est_usd: n / 10_000 })
      expect(texts[1]).toContain('under $0.01')
      expect(texts[3]).toContain('under $0.01')
      for (const t of texts) {
        expect(t).not.toContain('$0.00')
        expect(t).not.toContain('~under')
      }
    }), { numRuns: 4 })
    const [, sheet] = await everywhere({ ...post, submission: 'submitted', est_usd: 0 })
    expect(sheet).toContain('$0.00')
    expect(sheet).not.toContain('under $0.01')
  }, 90_000)
  it('OP26 money earned keeps two decimals', async () => {
    const [, sheet, , rowSheet] = await everywhere({ ...post, submission: 'approved', net_usd: 1.2345 })
    for (const text of [sheet, rowSheet]) {
      expect(text).toContain('$1.23')
      expect(text).not.toContain('$1.234')
    }
  }, 60_000)
})

/** the rate with all its decimals, at least two of them; worked out on the digits */
const rateWords = (millionths: number) => {
  const whole = Math.floor(millionths / 1e6)
  const decimals = String(millionths % 1e6).padStart(6, '0').replace(/0+$/, '').padEnd(2, '0')
  return `$${whole}.${decimals}`
}

describe('pay rates', () => {
  const listed = (usd: number): RawStatus => ({ ...world(), campaigns: [{ title: 'One Rate', source: 'vyro', status: 'joined', cpm: { youtube: usd } }] })
  const check = async (millionths: number) => {
    const want = new RegExp(`\\${rateWords(millionths)}(?![0-9])`)
    await loaded('campaigns', listed(millionths / 1e6))
    const row = screen.getByText('One Rate').closest('li')!
    expect(row.textContent).toMatch(want)
    await click(row.querySelector('button')!)
    expect(dialog().textContent).toMatch(want)
  }
  it('OP26 a pay rate is never rounded, on the list and in the dialog of the campaign', async () => {
    for (const m of [405_000, 1_500_000, 2_000_000, 1_000]) await check(m)
    const rate = fc.oneof(fc.integer({ min: 1, max: 9_999_999 }), fc.integer({ min: 1, max: 999 }).map(n => n * 1000))
    await fc.assert(fc.asyncProperty(rate, check), { numRuns: 12 })
  }, 90_000)
  it('OP13 the pay rate in the dialog of a post is not rounded', async () => {
    const s = posting([{ submission: 'submitted', views: 100, campaign: 'One Rate', campaign_key: 'k1' }], { campaigns: [{ key: 'k1', title: 'One Rate', cpm: { youtube: 0.405 } }] })
    await loaded('clips', s)
    await openDetails(userEvent.setup(), cardNames()[0])
    expect(dialog().textContent).toMatch(/\$0\.405(?![0-9])/)
  })
  it('OP26 CA3 rates that differ only behind the second decimal are two groups', async () => {
    await loaded('campaigns', { ...world(), campaigns: [{ title: 'One Rate', source: 'vyro', status: 'joined', cpm: { youtube: 0.405, tiktok: 0.41 } }] } as RawStatus)
    const row = screen.getByText('One Rate').closest('li')!.textContent!
    expect(row).toMatch(/\$0\.405(?![0-9])/)
    expect(row).toMatch(/\$0\.41(?![0-9])/)
  })
  it('CA11 expected pay below half a cent reads "up to under $0.01" words, not "$0.00"', async () => {
    const s = { ...world(), campaigns: [{ id: 'id1', title: 'One Rate', source: 'vyro', status: 'joined', cpm: { youtube: 1 } }], expected: [{ account: 'zz_a', platform: 'youtube', median_views: 100, campaigns: [{ campaign: 'id1', need: 500, expected_usd: 0.002 }] }] } as RawStatus
    await loaded('campaigns', s)
    const row = screen.getByText('One Rate').closest('li')!.textContent!
    expect(row).toContain('under $0.01')
    expect(row).not.toContain('$0.00')
    expect(row).not.toContain('~under')
  })
})

const withErrors = (errors: unknown) => ({ ...world(), errors }) as RawStatus
const section = (name: RegExp) => screen.queryByRole('heading', { name })?.closest('section') ?? null
/** the one quiet entry below the list: the folding box whose summary reads "Bot problems, k" */
const botBoxes = () => [...document.querySelectorAll<HTMLDetailsElement>('details')].filter(d => /^Bot problems/.test(d.querySelector(':scope > summary')?.textContent?.trim() ?? ''))
const counted = (text: string, word: string) => text.split(word).length - 1

describe('OP23 on Home', () => {
  it('OP23 the entry says what could not be read and what that does; the line with its ids only behind "Technical details"', async () => {
    await loaded('home', withErrors(['unreadable data: metrics: 3 rows (ids 71, 72)', 'unreadable data: campaigns: 1 row (id 73)', 'unreadable data: submissions: 2 rows', 'unreadable data: zq: 4 rows']))
    const needs = section(/^Needs you/)!
    const shown = plain(needs)
    for (const words of ['3 view counts could not be read', 'The views shown here leave them out.', '1 campaign could not be read', '2 payouts could not be read', 'Paid out may be higher than shown here.', "Some of the bot's data could not be read", 'Some figures here may be incomplete.']) expect(shown).toContain(words)
    expect(shown).not.toContain('1 campaigns')
    expect(counted(shown, 'Nothing for you to do')).toBeGreaterThanOrEqual(4)
    expect(plain()).not.toMatch(/ids 71|unreadable data/)
    const technical = [...needs.querySelectorAll('details')].map(d => d.textContent).join(' ')
    expect(technical).toContain('ids 71, 72')
    expect(technical).toContain('unreadable data: zq: 4 rows')
  })
})

describe('the lines of errors on Home', () => {
  it('OP24 other lines stand under one closed "Bot problems, k", once each, as sent only behind "Technical details"', async () => {
    const line = fc.stringMatching(/^[zqxj$%()]{1,20}$/).map(s => `QQ${s}QQ`)
    await fc.assert(fc.asyncProperty(fc.array(line, { minLength: 1, maxLength: 4 }), async lines => {
      await loaded('home', withErrors(lines))
      const boxes = botBoxes()
      expect(boxes).toHaveLength(1)
      const box = boxes[0]
      expect(box.open).toBe(false)
      expect(box.querySelector(':scope > summary')!.textContent!.trim()).toBe(`Bot problems, ${lines.length}`)
      expect(counted(box.textContent!, 'Nothing for you to do')).toBe(1)
      expect(counted(box.textContent!, 'The bot reported a problem.')).toBe(lines.length)
      const technical = [...box.querySelectorAll('details')].map(d => d.textContent).join(' ')
      for (const l of lines) expect(counted(technical, l)).toBeGreaterThanOrEqual(1)
      expect(plain()).not.toContain('QQ')
      // the box of bot problems stands in the same column, below the list: the list is what is left without the folding boxes
      expect(plain(section(/^Needs you/)!)).not.toContain('The bot reported a problem.')
    }), { numRuns: 15 })
  }, 90_000)
  it('OP24 a line a person must act on is in "Needs you" with its act, and not under "Bot problems"', async () => {
    await loaded('home', withErrors(['QQ no space left on device', 'zq fault']))
    const needs = section(/^Needs you/)!
    expect(needs.textContent).toContain('The disk of the PC is full')
    expect(needs.textContent).toContain('Free up space on the PC')
    const [box] = botBoxes()
    expect(box.querySelector(':scope > summary')!.textContent!.trim()).toBe('Bot problems, 1')
    expect(box.textContent).not.toContain('The disk of the PC is full')
    expect(box.textContent).not.toContain('no space left')
  })
  it('OP24 entries of "Bot problems" do not stop "Needs you" from saying "Nothing right now"', async () => {
    const quiet = posting([], { loop: { alive: true }, paused: false, blocks: [], muted: [], needs_you: [], time: at(1), errors: ['zq fault'] })
    await loaded('home', quiet)
    expect(section(/^Needs you/)!.textContent).toContain('Nothing right now')
    expect(botBoxes()).toHaveLength(1)
  })
  it('OP24 without such a line there is no "Bot problems", and nothing of the wrong kind breaks Home', async () => {
    for (const errors of [undefined, null, [], 'zq', 7, {}, [null, 5, {}, '  '], ['unreadable data: zq: 4 rows']]) {
      await loaded('home', withErrors(errors))
      expect(botBoxes()).toHaveLength(0)
      expect(plain()).not.toMatch(/NaN|\[object|undefined/)
    }
  })
})

describe('one post', () => {
  it('CL5 one post is "1 post" on every screen', async () => {
    const s = posting([{ views: 500, submission: 'submitted', campaign: 'Made Up Show' }], { accounts: [{ account: 'zz_alpha', platform: 'youtube', posts: 1, views: 500, views_read: 1 }], research: { learned: [{ dimension: 'caption_preset', arm: 'x', n: 1, views_mean: 5 }], references: [], changes: [{ ts: at(5), line: 'zq', n_obs: 1 }] } })
    for (const name of ['home', 'clips', 'campaigns', 'research'] as const) {
      await loaded(name, s)
      const found = /.{0,120}(^|[^0-9,.])1 posts.{0,60}/.exec(document.body.textContent!)
      expect(found && `${name}: ${found[0]}`).toBeNull()
    }
  })
})

describe('a waiting clip', () => {
  it('CL12 its card shows no views figure, as that of a held clip', async () => {
    for (const why_code of ['waits_for_slot', 'needs_check']) {
      await loaded('clips', posting([], { stored_clips: [{ clip_id: 'h', title: 'Waits its turn', account: 'zz_alpha', platform: 'youtube', state: 'held', why_code }] }))
      expect(cards()).toHaveLength(1)
      expect(cards()[0].textContent).not.toMatch(/Not read|views/i)
    }
  })
})
