// @vitest-environment jsdom
// The rules added with 8abea2c: BR1, OS7, OS8, CL9, CL10. Made-up data only; expected values are worked out from the rules.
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

import { FILTERS } from '../src/desk/clips'
import { toDesk } from '../src/desk/model'
import type { Post } from '../src/desk/model'
import type { RawStatus } from '../src/desk/types'
import { answers, bot, failed, ok, resetFakes } from './fakes'
import { go, show } from './harness'
import { row } from './make'
import { world } from './world'
import { cardNames, cards } from './cards'

beforeEach(() => { resetFakes(); localStorage.clear(); go.mockReset() })
afterEach(() => { cleanup(); vi.useRealTimers() })

const reads = (s: RawStatus = world()) => bot.read.mockResolvedValue(ok(s))
const loaded = async (name: 'home' | 'clips' | 'campaigns' | 'research', s?: RawStatus) => {
  reads(s)
  const r = show(name)
  await screen.findByText(/Bot reported/)
  return r
}
const settled = () => act(async () => { await new Promise(r => setTimeout(r, 200)) })
const fig = (name: string) => within(screen.getByLabelText('Money')).getByText(name).parentElement!.textContent!.slice(name.length)
const lane = (account: string) => screen.getAllByText(account)[0].closest('[data-account-id], li')! as HTMLElement
const tiles = (account: string) => within(lane(account)).queryAllByRole('button')
const rows = (c: HTMLElement) => [...c.querySelectorAll<HTMLElement>('ul.dk-rows > li')]
const titles = (c: HTMLElement) => rows(c).map(r => r.querySelector('strong')!.textContent)
const group = (name: string) => within(screen.getByRole('group', { name }))
const chip = (g: string, start: string) => group(g).getByRole('button', { name: new RegExp(`^${start}`) })
const chipN = (b: HTMLElement) => Number(b.querySelector('span')!.textContent!.replace(/\D/g, ''))
const dialog = () => document.querySelector<HTMLDialogElement>('dialog[open]')
const barWidth = (el: HTMLElement) => parseFloat(el.querySelector('.dk-meter rect:not(.dk-meter-all)')!.getAttribute('width')!)



const at = (min: number) => new Date(Date.now() - min * 60_000).toISOString()
const marks = () => {
  const g = screen.queryByRole('group', { name: 'Views by posting time' })
  return g ? within(g).queryAllByRole('button') : []
}
const titleText = () => screen.queryByText('Views by posting time', { exact: false })

describe('BR1', () => {
  it('BR1 after a failed read the last good data stays, with its age', async () => {
    await loaded('home')
    bot.read.mockResolvedValue(failed('Made-up: the line is down'))
    await userEvent.setup().click(screen.getByRole('button', { name: 'Read again' }))
    await settled()
    expect(fig('Approved')).toBe('$41.25')
    expect(document.body.textContent).toContain('2 min ago')
  })
})

describe('OS7', () => {
  const stop = fc.record({
    lane: fc.constantFrom('post', 'render', 'submit', 'track', 'scout', 'fetch', 'zz_new'),
    status: fc.constantFrom('needs_owner', 'cooling', 'ok'),
    on_purpose: fc.constantFrom(true, false, null, undefined),
    listedStop: fc.boolean()
  })
  it('OS7 every stop that needs the owner is in exactly one of the two places', () => {
    fc.assert(fc.property(fc.array(stop, { maxLength: 6 }), list => {
      const muted = list.map(m => ({
        lane: m.lane, status: m.status, error: 'made-up',
        ...(m.on_purpose === undefined ? {} : { on_purpose: m.on_purpose }),
        // OP11: the one listed stop, by signature and exact time
        sig: m.listedStop ? '2a87cd64c39d' : 'zz', muted_at: m.listedStop ? '2027-01-31T23:51:08+00:00' : '2026-12-24T01:00:00+00:00'
      }))
      const now = Date.now()
      const d = toDesk({ time: at(1), loop: { alive: true }, paused: false, blocks: [], muted } as RawStatus, now)
      const open = list.filter(m => m.status === 'needs_owner')
      const meant = open.filter(m => m.on_purpose === true || (m.on_purpose === undefined && m.listedStop))
      expect(d.resting).toHaveLength(meant.length)
      expect(d.needs).toHaveLength(open.length - meant.length)
      for (const line of d.resting) expect(line).toMatch(/^.+: stopped on purpose$/)
    }), { numRuns: 1000 })
  })
})

describe('OS8', () => {
  const posts = (list: { views: number | null; time: boolean; account: string }[]) => {
    const s = world()
    s.posts = list.map((p, i) => ({
      id: i + 1, account: p.account, platform: 'youtube', title: `Graph clip ${i + 1}`, submission: 'submitted',
      views: p.views, posted_at: p.time ? at(100 + i * 50) : null
    }))
    s.recent_posts = s.posts
    return s
  }
  const full = (n: number) => Array.from({ length: n }, () => ({ views: 100, time: true, account: 'zz_alpha' }))

  it('OS8 one mark per post with known views and time, on every account, none below two', async () => {
    const one = fc.record({ views: fc.constantFrom<number | null>(null, 0, 5, 90000), time: fc.boolean(), account: fc.constantFrom('zz_alpha', 'zz_beta') })
    await fc.assert(fc.asyncProperty(fc.array(one, { maxLength: 8 }), async list => {
      cleanup()
      await loaded('home', posts(list))
      const n = list.filter(p => p.views !== null && p.time).length
      expect(marks()).toHaveLength(n < 2 ? 0 : n)
      expect(!!titleText()).toBe(n >= 2)
    }), { numRuns: 40 })
  }, 90_000)
  it('OS8 counts posts that are not among the three tiles of an account', async () => {
    await loaded('home', posts(full(7)))
    expect(marks()).toHaveLength(7)
  })
  it('OS8 a mark opens its own post, by click and by keyboard, and Escape closes it', async () => {
    const s = posts([{ views: 111, time: true, account: 'zz_alpha' }, { views: 222, time: true, account: 'zz_beta' }])
    await loaded('home', s)
    const user = userEvent.setup()
    const mark = (views: number) => marks().find(m => m.getAttribute('aria-label')!.startsWith(`${views} views`))!
    await user.click(mark(111))
    expect(dialog()!.textContent).toContain('Graph clip 1')
    await user.keyboard('{Escape}')
    expect(dialog()).toBeNull()
    mark(222).focus()
    await user.keyboard('{Enter}')
    expect(dialog()!.textContent).toContain('Graph clip 2')
  })
})

const NAMES = ['All', 'Ready', 'Waiting', 'Held', 'Pending', 'Approved', 'Paid', 'Problems']
const WHERE: Record<string, string | null> = {
  ready: 'Ready', posting: 'Ready', pending: 'Pending', approved: 'Approved', paid: 'Paid',
  rejected: 'Problems', not_submitted: 'Problems', waiting: 'Waiting', held: 'Held', blocked: 'Problems', unconfirmed: 'Problems',
  lost: 'Problems', failed: 'Problems', unknown: 'Problems', warmup: null, no_campaign: null, made: null, unpaid: null
}

describe('CL9', () => {
  it('CL9 eight filters in order; each row is in All and at most one other; All is the sum', () => {
    const state = fc.constantFrom(...(Object.keys(WHERE) as Post['state'][]))
    fc.assert(fc.property(fc.array(state, { maxLength: 40 }), states => {
      expect(FILTERS.map(f => f.name)).toEqual(NAMES)
      const list = states.map(s => row({ state: s }))
      const n = Object.fromEntries(FILTERS.map(f => [f.name, list.filter(f.fits).length]))
      for (const r of list) expect(FILTERS.filter(f => f.fits(r)).map(f => f.name)).toEqual(WHERE[r.state] ? ['All', WHERE[r.state]] : ['All'])
      const outside = states.filter(s => WHERE[s] === null).length
      expect(n.All).toBe(n.Ready + n.Waiting + n.Held + n.Pending + n.Approved + n.Paid + n.Problems + outside)
    }))
  })

  const mixed = () => {
    const s = world()
    const p = (id: number, account: string, title: string, o: object) => ({ id, account, platform: 'youtube', title, campaign: 'Made Up Show', submission: 'submitted', posted_at: at(id * 10), ...o })
    s.stored_clips = []
    s.posts = [
      p(1, 'zz_alpha', 'Waiting', {}),
      p(2, 'zz_alpha', 'Lost one', { submission: 'none', status: 'lost' }),
      p(3, 'zz_beta', 'Warm one', { campaign: 'warm-up: Some Person', warmup: true, submission: 'not needed' }),
      p(4, 'zz_beta', 'Other show', { campaign: 'Second Show', submission: 'approved' })
    ]
    return s
  }
  // with a campaign chosen the group also holds the button that drops it, which is not a filter
  const counts = () => group('State').getAllByRole('button').map(b => b.textContent!.replace(/\s+/g, ' ').trim()).filter(t => NAMES.some(n => t.startsWith(`${n} `)))

  it('CL9 all eight are always drawn, empty ones with 0', async () => {
    const s = world()
    s.posts = []
    s.recent_posts = []
    s.stored_clips = [{ clip_id: 'h', title: 'Only one', account: 'zz_alpha', state: 'held' }]
    await loaded('clips', s)
    expect(counts()).toEqual(['All 1', 'Ready 0', 'Waiting 0', 'Held 1', 'Pending 0', 'Approved 0', 'Paid 0', 'Problems 0'])
  })
  it('CL9 counts follow the account filter, and each row shows its exact state', async () => {
    await loaded('clips', mixed())
    const user = userEvent.setup()
    expect(counts()).toEqual(['All 4', 'Ready 0', 'Waiting 0', 'Held 0', 'Pending 1', 'Approved 1', 'Paid 0', 'Problems 1'])
    await user.click(chip('State', 'Problems'))
    expect(cardNames()).toEqual(['Lost one'])
    expect(cards()[0].textContent).toContain('Not found online')
    await user.click(chip('Account', 'zz_beta'))
    expect(counts()).toEqual(['All 2', 'Ready 0', 'Waiting 0', 'Held 0', 'Pending 0', 'Approved 1', 'Paid 0', 'Problems 0'])
    await user.click(chip('State', 'All'))
    expect(cardNames().sort()).toEqual(['Other show', 'Warm one'])
  })
  it('CL9 counts follow the campaign filter', async () => {
    reads(mixed())
    show('clips', 'Second Show')
    await screen.findByText(/Bot reported/)
    expect(counts()).toEqual(['All 1', 'Ready 0', 'Waiting 0', 'Held 0', 'Pending 0', 'Approved 1', 'Paid 0', 'Problems 0'])
  })
})

describe('CL10', () => {
  const head = () => document.querySelector('.dk-blank')?.textContent ?? ''
  const open = async (name: 'clips' | 'campaigns', change: (s: any) => void) => {
    const s = world()
    change(s)
    await loaded(name, s)
    await settled()
  }
  /** a computer that has read the bot before and cannot now */
  const unread = async (name: 'clips' | 'campaigns') => {
    await loaded(name)
    cleanup()
    bot.read.mockResolvedValue(failed('Made-up: the line is down'))
    show(name)
    await settled()
  }
  const noClips = (s: any) => { s.posts = []; s.recent_posts = []; s.stored_clips = [] }

  it.each([['clips', 'Held clip'], ['campaigns', 'Made Up Show']] as const)(
    'CL10 %s: a read that fails after a good one keeps the rows and says why, with Try again', async (name, kept) => {
      await unread(name)
      expect(document.body.textContent).toContain(kept)
      expect(document.body.textContent).toContain('Made-up: the line is down')
      expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy()
      expect(document.body.textContent).not.toMatch(/No clips yet|No campaigns read yet/)
    })
  it('CL10 R4 clips: lists that were not sent say Clips unavailable and never look empty', async () => {
    await open('clips', s => { delete s.posts; delete s.recent_posts; delete s.stored_clips })
    expect(head()).toContain('Clips unavailable') // R4
    expect(head()).not.toMatch(/unknown|add-on/i) // R4
    expect(head()).toMatch(/sent no|not sent|does not send/i)
    expect(head()).not.toContain('No clips yet')
  })
  it('CL10 clips: empty lists are "No clips yet"', async () => {
    await open('clips', noClips)
    expect(head()).toContain('No clips yet')
    expect(head()).not.toMatch(/unknown/i)
  })
  it('CL10 R4 clips: an unread list of stored clips says unavailable, never "No clips yet"', async () => {
    await open('clips', s => { noClips(s); s.stored_clips = null })
    expect(head()).toMatch(/unavailable/i) // R4
    expect(head()).not.toMatch(/unknown|add-on/i) // R4
    expect(head()).not.toContain('No clips yet') // R4
  })
  it('CL10 R4 campaigns: not sent says Campaign list unavailable and why', async () => {
    await open('campaigns', s => { delete s.campaigns })
    expect(head()).toContain('Campaign list unavailable') // R4
    expect(head()).not.toMatch(/unknown|add-on/i) // R4
    expect(head()).toMatch(/did not|sent no|not sent/i) // R4
    expect(head()).not.toContain('No campaigns') // R4
  })
  it('CL10 R4 campaigns: an empty list shows plain words without "add-on" or "unknown"', async () => {
    await open('campaigns', s => { s.campaigns = [] })
    expect(head()).toContain('No campaigns read yet')
    cleanup()
    answers.researchStatus = { available: false, reason: 'Made-up: no add-on' }
    await open('campaigns', s => { s.campaigns = [] })
    expect(head()).toContain('No campaigns to show') // R4
    expect(head()).not.toMatch(/add-on|unknown/i) // R4
  })
})

// ruled 2026-12-24: a computer that never read the bot shows why, and Try again
describe('CL10 on a computer that never read the bot', () => {
  const head = () => document.querySelector('.dk-blank')?.textContent ?? ''
  const why = 'Made-up: sign in to GitHub first'
  const never = async (name: 'clips' | 'campaigns', addon: boolean) => {
    if (!addon) answers.researchStatus = { available: false, reason: 'Made-up: no add-on' }
    bot.read.mockResolvedValue({ ok: false, error: 'signed_out', message: why })
    show(name)
    await settled()
  }
  it.each([['clips', true], ['clips', false], ['campaigns', true], ['campaigns', false]] as const)(
    'CL10 R4 %s (add-on %s) shows unavailable with the reason and Try again, which reads again', async (name, addon) => {
      await never(name, addon)
      expect(document.body.textContent).toContain(why)
      expect(head()).toContain(name === 'clips' ? 'Clips unavailable' : 'Campaign list unavailable') // R4
      expect(head()).not.toMatch(/unknown|add-on/i) // R4
      // the why is that the bot was not read, never that it sent no list
      expect(head()).not.toMatch(/sent no|not sent|does not send/i)
      expect(document.body.textContent).not.toContain('No clips yet')
      expect(document.body.textContent).not.toContain('No campaigns read yet')
      expect(bot.read).toHaveBeenCalledTimes(1)
      bot.read.mockResolvedValue(ok(world()))
      await userEvent.setup().click(screen.getByRole('button', { name: 'Try again' }))
      await settled()
      expect(bot.read).toHaveBeenCalledTimes(2)
      expect(document.body.textContent).toContain(name === 'clips' ? 'Held clip' : 'Made Up Show')
      expect(document.body.textContent).not.toContain(why)
    })
})
