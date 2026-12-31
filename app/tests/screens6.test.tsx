// @vitest-environment jsdom
// The rules as changed with c7df44a, on the screens: OP1, OP20, OP21, CL9, CL11, CA3, CA14, RE1, RE2, RE3, RE6.
import { readFileSync } from 'node:fs'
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
import { card, cardNames, cards, detailsButton, openDetails } from './cards'

beforeEach(() => { resetFakes(); localStorage.clear() })
afterEach(() => { cleanup(); document.head.querySelectorAll('style').forEach(s => s.remove()) })

const loaded = async (name: 'home' | 'clips' | 'campaigns' | 'research', s: RawStatus = world()) => {
  bot.read.mockResolvedValue(ok(s))
  const r = show(name)
  await screen.findByText(/Bot reported/)
  await act(async () => { await new Promise(res => setTimeout(res, 50)) })
  return r
}
const style = (sheet = 'src/desk/desk.css') => {
  const el = document.createElement('style')
  // jsdom resolves no custom properties: each colour token gets its own made-up colour
  const tones: Record<string, string> = { dim: 'rgb(1, 1, 1)', green: 'rgb(2, 2, 2)', red: 'rgb(3, 3, 3)', amber: 'rgb(4, 4, 4)' }
  el.textContent = readFileSync(sheet, 'utf8').replace(/var\(--(dim|green|red|amber)\)/g, (_, n) => tones[n])
  document.head.append(el)
}
const at = (min: number) => new Date(Date.now() - min * 60_000).toISOString()
const dialog = () => document.querySelector<HTMLDialogElement>('dialog[open]')
const tile = (start: string) => screen.getByRole('button', { name: new RegExp(`, ${start}`) })
const barWidth = (el: Element) => parseFloat(el.querySelector('.dk-meter rect:not(.dk-meter-all)')!.getAttribute('width')!)

/** a bot with exactly these posts on one account */
const posting = (list: object[]): RawStatus => {
  const posts = list.map((o, i) => ({
    id: i + 1, account: 'zz_alpha', platform: 'youtube', title: `Made title ${i + 1}`, campaign: 'Made Up Show',
    url: `https://youtu.be/madeupvid${50 + i}`, posted_at: at(100 + i), submission: 'submitted', ...o
  }))
  return { ...world(), posts, recent_posts: posts, stored_clips: [], post_plan: [{ account: 'zz_alpha' }] }
}

describe('OP1 the two that lead', () => {
  it('OP1 Approved then Paid out stand first, in the same and largest size', async () => {
    style()
    await loaded('home')
    const money = screen.getByLabelText('Money')
    const names = [...money.querySelectorAll('dt')].map(d => d.textContent)
    expect(names.slice(0, 2)).toEqual(['Approved', 'Paid out'])
    const size = (name: string) => getComputedStyle(within(money).getByText(name).parentElement!.querySelector('dd')!).fontSize
    expect(size('Paid out')).toBe(size('Approved'))
    const largest = (v: string) => parseFloat(v.replace(/^clamp\([^,]+,[^,]+,\s*/, ''))
    for (const other of names.slice(2)) expect(largest(size(other!))).toBeLessThan(largest(size('Approved')))
  })
  it('OP1 the estimate of a post short of its need is nowhere drawn as money', async () => {
    const s = posting([{ views: 100, need: 9000, est_usd: 7777.77 }])
    s.earnings = { paid_usd: 0, est_usd: 8888.88, posts: 1, tracked: 1 }
    const user = userEvent.setup()
    for (const name of ['home', 'clips'] as const) {
      await loaded(name, s)
      expect(document.body.textContent).not.toMatch(/7,?777|8,?888/)
      await user.click(name === 'home' ? tile('100 of') : detailsButton(cardNames()[0]))
      expect(dialog()).not.toBeNull()
      expect(document.body.textContent).not.toMatch(/7,?777|8,?888/)
      cleanup()
    }
  })
})

describe('OP20', () => {
  const one = fc.record({
    submission: fc.constantFrom('submitted', 'approved', 'rejected', 'paid'),
    warmup: fc.constantFrom(false, false, true),
    views: fc.constantFrom<number | null>(null, 0, 499, 500, 501),
    need: fc.constantFrom<number | null>(null, 500),
    bound: fc.boolean()
  })
  const raw = (p: { submission: string; warmup: boolean; views: number | null; need: number | null; bound: boolean }) => ({
    submission: p.submission, warmup: p.warmup, views: p.views, est_usd: 3,
    ...(p.need === null ? {} : p.bound ? { min_views: p.need } : { need: p.need })
  })
  const short = (p: { submission: string; warmup: boolean; views: number | null; need: number | null }) =>
    !p.warmup && (p.submission === 'submitted' || p.submission === 'approved') && p.views !== null && p.need !== null && p.views < p.need

  const lists = fc.array(one, { minLength: 1, maxLength: 3 })
  const squash = (el: Element) => el.textContent!.replace(/\s+/g, ' ')
  /** what stands on a card or in its details, without the campaign's rate, which is no money of the post */
  const withoutRate = (el: Element) => {
    const copy = el.cloneNode(true) as HTMLElement
    copy.querySelector('.dk-clip-rate')?.remove()
    copy.querySelectorAll('dt').forEach(t => { if (t.textContent === 'Pay per 1,000 views') t.parentElement!.remove() })
    return squash(copy)
  }

  it('OP20 home: a short post says "of n views needed", with no bar and no dollars', async () => {
    await fc.assert(fc.asyncProperty(lists, async list => {
      cleanup()
      await loaded('home', posting(list.map(raw)))
      list.forEach((p, i) => {
        const title = `Made title ${i + 1}`
        // post 1 is the newest: it stands last on Home
        const el = [...document.querySelectorAll<HTMLElement>('.dk-tile')].reverse()[i]
        const text = squash(el)
        if (short(p)) {
          expect(text, title).toContain(`of 500${p.bound ? ' or more' : ''} views needed`)
          expect(el.querySelector('.dk-meter'), title).toBeNull()
          expect(text).toContain(`${p.views}`)
          expect(text).not.toContain('$')
        } else {
          expect(text, title).not.toContain('needed')
          // a warm-up or a state without posting figures is not the point here
          if (p.views !== null) expect(el.querySelector('.dk-meter'), title).not.toBeNull()
        }
      })
    }), { numRuns: 30 })
  }, 90_000)

  it('OP20 clips: the card of a short post shows its views, no bar and no money of the post', async () => {
    await fc.assert(fc.asyncProperty(lists, async list => {
      cleanup()
      await loaded('clips', posting(list.map(raw)))
      expect(cards()).toHaveLength(list.length)
      list.forEach((p, i) => {
        const title = `Made title ${i + 1}`
        const el = card(title)
        expect(withoutRate(el), title).not.toContain('needed')
        expect(el.querySelector('.dk-meter, progress'), title).toBeNull()
        if (short(p)) {
          expect(withoutRate(el), title).toContain(`${p.views} views`)
          expect(withoutRate(el), title).not.toContain('$')
        }
      })
    }), { numRuns: 30 })
  }, 90_000)

  it('OP20 clips: the details of a short post say "of n views needed", with no dollars of the post', async () => {
    const short1 = fc.record({ submission: fc.constantFrom('submitted', 'approved'), views: fc.constantFrom(0, 499), bound: fc.boolean() })
    await fc.assert(fc.asyncProperty(short1, async p => {
      cleanup()
      await loaded('clips', posting([raw({ ...p, warmup: false, need: 500 })]))
      const d = await openDetails(userEvent.setup(), 'Made title 1')
      expect(squash(d)).toContain(`of 500${p.bound ? ' or more' : ''} views needed`)
      expect(withoutRate(d)).not.toContain('$')
    }), { numRuns: 4 })
  }, 90_000)
})

describe('OP21', () => {
  it('OP21 a post of Home without a campaign shows its title in the place of the campaign', async () => {
    const text = fc.constantFrom<string | null>(null, 'Zq Title')
    const camp = fc.constantFrom<string | null>(null, 'Made Up Show', 'warm-up: Some Person')
    await fc.assert(fc.asyncProperty(text, camp, async (title, campaign) => {
      cleanup()
      await loaded('home', posting([{ title, campaign, views: 4321, submission: campaign === 'Made Up Show' ? 'submitted' : 'not needed' }]))
      const el = tile('4,321')
      const named = campaign === 'Made Up Show' ? campaign : title
      if (named) expect(el.textContent).toContain(named)
      expect(el.textContent).not.toMatch(/Some Person|null|undefined|Untitled/)
    }), { numRuns: 12 })
  }, 60_000)
})

describe('CL9 Held', () => {
  it('CL9 a held clip has its own filter and no warning colour', async () => {
    style()
    style('src/desk/ux-b.css')
    const s = posting([{ views: 1 }, { views: 1, submission: 'rejected' }, { views: 1, submission: 'none' }])
    s.stored_clips = [{ clip_id: 'h', title: 'Waits its turn', account: 'zz_alpha', state: 'held' }]
    await loaded('clips', s)
    // the one line of a card: the views, the state, or the one warning
    const colour = (name: string) => getComputedStyle(card(name).querySelector('.dk-clip-summary > *')!).color
    const calm = colour('Made title 1')
    expect(calm).toBe('rgb(1, 1, 1)')
    expect(card('Waits its turn').querySelector('.dk-clip-summary')!.textContent).toContain('Held back')
    expect(colour('Waits its turn')).toBe(calm)
    expect(colour('Made title 2')).not.toBe(calm)
    expect(colour('Made title 3')).not.toBe(calm)
    await userEvent.setup().click(within(screen.getByRole('group', { name: 'State' })).getByRole('button', { name: /^Held/ }))
    expect(cardNames()).toEqual(['Waits its turn'])
  })
})

describe('CL11 on the screen', () => {
  const stored = (o: object): RawStatus => ({ ...posting([]), stored_clips: [{ clip_id: 'h', title: 'Waits its turn', platform: 'youtube', state: 'held', ...o }] })
  it('CL11 "No account yet" only for a stored clip without a reason', async () => {
    const user = userEvent.setup()
    for (const why of [null, 'Made-up: waits for the account of Jo']) {
      await loaded('clips', stored({ why }))
      if (why !== null) expect(card('Waits its turn').textContent).not.toContain('No account yet')
      const d = await openDetails(user, 'Waits its turn')
      expect(d.textContent!.includes('No account yet')).toBe(why === null)
      cleanup()
    }
  })
  it('CL11 the dialog of a clip that is not posted draws pay and needed views only when known', async () => {
    const user = userEvent.setup()
    await loaded('clips', stored({ campaign: 'Nowhere Listed', account: 'zz_alpha' }))
    expect((await openDetails(user, 'Waits its turn')).textContent).not.toMatch(/Pay per 1,000 views|Views before it pays/)
    cleanup()
    await loaded('clips', stored({ campaign: 'Made Up Show', account: 'zz_alpha' }))
    const text = (await openDetails(user, 'Waits its turn')).textContent!
    // whatever is drawn is a known number, never a word for unknown
    expect(text).not.toMatch(/Pay per 1,000 views\s*Unknown|Views before it pays\s*(Unknown|Not)/)
  })
})

const campaignRow = (title: string) => screen.getByText(title).closest('li')!
describe('CA14 on the list', () => {
  const s = (live: number) => ({ ...world(), sources: { vyro: { live }, clipster: { live: 3 } } })
  it('CA14 a cut list says both numbers below it', async () => {
    const { container } = await loaded('campaigns', s(60))
    // four campaigns sent, 63 live
    const line = [...container.querySelectorAll('p')].find(p => /63/.test(p.textContent!))!
    expect(line.textContent).toMatch(/(^|\D)4(\D|$)/)
  })
  it('CA14 a whole list says nothing about it', async () => {
    const { container } = await loaded('campaigns', s(1))
    expect([...container.querySelectorAll('p')].some(p => /live/i.test(p.textContent!))).toBe(false)
  })
})

const lesson = (title: string) => screen.getByRole('heading', { name: title }).parentElement!
const research = (o: object): RawStatus => ({ ...world(), research: { learned: [], references: [], ...o } })

describe('RE1 RE2 on the screen', () => {
  it('RE2 every group of a lesson is drawn, none is cut, with its number of posts', async () => {
    const ns = fc.array(fc.integer({ min: 1, max: 9 }), { minLength: 1, maxLength: 14 })
    await fc.assert(fc.asyncProperty(ns, async list => {
      cleanup()
      await loaded('research', research({ learned: list.map((n, i) => ({ dimension: 'caption_preset', arm: `group${i}x`, n, views_mean: i + 1 })) }))
      const items = [...lesson('Caption style').querySelectorAll('li')].map(l => l.textContent!.toLowerCase())
      expect(items).toHaveLength(list.length)
      list.forEach((n, i) => {
        const item = items.find(t => t.includes(`group${i}x`))!
        expect(item).toMatch(new RegExp(`${n} posts?`))
        expect(item.includes('too few')).toBe(n < 5)
      })
    }), { numRuns: 25 })
  }, 90_000)
  it('RE1 a campaign group is drawn as the marketplace with paid per view', async () => {
    await loaded('research', research({ learned: [{ dimension: 'campaign_group', arm: 'contentrewards:cpm', n: 5, views_mean: 2 }] }))
    const text = lesson('Campaign').textContent!
    expect(text).toContain('Content Rewards')
    expect(text).toContain('paid per view')
    expect(text).not.toMatch(/contentrewards|cpm/)
  })
})

describe('RE3 six campaigns', () => {
  const mine = (campaigns: number) => {
    const list: object[] = []
    for (let c = 0; c < campaigns; c++) {
      // the last two have one post each with far more views: too few, so they stand after the others
      const few = campaigns > 6 && c >= campaigns - 2
      for (let k = 0; k < (few ? 1 : 5); k++) list.push({ campaign: `Show ${c}`, views: few ? 1_000_000 : 100 * (c + 1) })
    }
    const s = posting(list)
    s.research = { learned: [], references: [] }
    s.campaigns = []
    return s
  }
  const block = () => screen.getByText('Show 5', { selector: 'li > span' }).closest('ul')!.parentElement!
  it('RE3 the first six are drawn, a line says how many are not, bars against the largest drawn', async () => {
    await loaded('research', mine(9))
    const items = [...block().querySelectorAll('li')]
    expect(items).toHaveLength(6)
    expect(block().textContent).toMatch(/(^|\D)3 more campaigns/)
    expect(Math.max(...items.map(barWidth))).toBeCloseTo(100, 5)
  })
  it('RE3 six campaigns need no line', async () => {
    await loaded('research', mine(6))
    expect(block().querySelectorAll('li')).toHaveLength(6)
    expect(block().textContent).not.toMatch(/not shown|more campaign/)
  })
})

describe('OP16 on the screen', () => {
  it('OP16 the dialog of a failed post has the sent text behind Technical details', async () => {
    await loaded('clips', posting([{ status: 'failed_safe', submission: null, error: 'step failed: zq select the file' }]))
    const d = await openDetails(userEvent.setup(), 'Made title 1')
    expect(d.textContent).toContain('Posting failed')
    expect(d.textContent).toContain('The upload page did not work as expected')
    const details = within(d).getByText('Technical details').closest('details')!
    expect(details.open).toBe(false)
    expect(details.textContent).toContain('step failed: zq select the file')
    expect(d.textContent!.replace(details.textContent!, '')).not.toContain('zq select')
  })
})
