// @vitest-environment jsdom
// The newer rules as a user sees them. Made-up data only; expected values are worked out from the rules.
import { act, cleanup, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/api', async o => ({ ...(await o<object>()), api: (await import('./fakes')).fakeApi }))
vi.mock('../src/desk/source', async () => {
  const f = await import('./fakes')
  return { readDesk: () => f.bot.read(), openLink: (u: string) => f.bot.open(u) }
})
vi.mock('@tauri-apps/api/event', () => ({ listen: async () => () => {} }))

import type { RawStatus } from '../src/desk/types'
import { answers, bot, ok, resetFakes } from './fakes'
import { go, show } from './harness'
import { world } from './world'
import { card, cardNames, cards, closeDetails, openDetails } from './cards'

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


const home = () => document.body.textContent!

describe('Home', () => {
  it('OP17 a sum that covers only some posts says how many; a full one does not', async () => {
    const s = world()
    s.money = { approved_net_usd: 4, approved_posts: 16, approved_posts_read: 14, pending_net_usd: 2, pending_posts: 3, pending_posts_read: 3 }
    await loaded('home', s)
    expect(fig('Approved')).toContain('14 of 16 posts read')
    expect(fig('Pending')).toBe('$2.00')
  })
  it('OP10 a null time while only waiting is "Not set yet"; an absent time is not', async () => {
    const s = world()
    s.post_plan = [
      { account: 'zz_alpha', clip_title: 'Waiting clip', next_slot_at: null, reason: 'no pacing slot' },
      { account: 'zz_beta', clip_title: 'Other clip', reason: 'no pacing slot' }
    ]
    await loaded('home', s)
    expect(lane('zz_alpha').textContent).toContain('Not set yet')
    expect(lane('zz_beta').textContent).not.toContain('Not set yet')
    expect(lane('zz_beta').textContent).toMatch(/unknown/i)
  })
  it('OP11 nobody knows who stopped it: the text says so; until is drawn for every stop that has it', async () => {
    const s = world()
    s.muted = [
      { lane: 'post', status: 'needs_owner', on_purpose: null, until: 'the made-up thing happens', sig: 'a', muted_at: new Date().toISOString() },
      { lane: 'scout', status: 'needs_owner', on_purpose: false, until: 'another made-up day', sig: 'b', muted_at: new Date().toISOString() }
    ]
    await loaded('home', s)
    expect(home()).toContain('unless you stopped it')
    expect(home().split('unless you stopped it')).toHaveLength(2)
    expect(home()).toContain('the made-up thing happens')
    expect(home()).toContain('another made-up day')
  })
  it('OP9 a failed try is not a tile', async () => {
    const s = world()
    s.posts = [...s.posts!, { id: 99, account: 'zz_gamma', status: 'failed', title: 'Failed try', error: 'made-up' }]
    await loaded('home', s)
    expect(lane('zz_gamma')).toBeTruthy()
    expect(lane('zz_gamma').querySelectorAll('.dk-tile')).toHaveLength(0)
    expect(lane('zz_gamma').textContent).not.toContain('Failed try')
  })
})

describe('Clips', () => {
  it('OP15 CL7 a warm-up is drawn as one, its person never as a campaign, and nothing is "Untitled"', async () => {
    const s = world()
    s.posts = [{ id: 1, account: 'zz_alpha', platform: 'youtube', campaign: 'warm-up: Some Person', warmup: true, posted_at: new Date().toISOString(), submission: 'not needed', views: 5 }]
    s.stored_clips = [{ clip_id: 'z', account: 'zz_alpha', state: 'ready', campaign: 'warm-up: Other Person' }]
    await loaded('clips', s)
    expect(cards()).toHaveLength(2)
    expect(document.querySelector('main')!.textContent).not.toMatch(/Some Person|Other Person|Untitled/)
    expect(cardNames().join(' ')).not.toMatch(/Some Person|Other Person|Untitled/)
    const user = userEvent.setup()
    // the posted one and the stored one, each through its own View details
    for (const name of cardNames()) {
      const d = await openDetails(user, name)
      expect(d.textContent).toMatch(/Warm-up|Only warms the account up/)
      expect(d.textContent).not.toMatch(/Some Person|Other Person|Pay per|estimate/i)
      await closeDetails(user)
    }
  })
  it('CL8 a failed try with nothing newer is listed as failed, one that was retried is not', async () => {
    const s = world()
    s.stored_clips = []
    s.posts = [
      { id: 3, account: 'zz_alpha', clip_id: 'x', status: 'posted', submission: 'submitted', title: 'Went through' },
      { id: 2, account: 'zz_alpha', clip_id: 'x', status: 'failed', title: 'First try' },
      { id: 1, account: 'zz_alpha', clip_id: 'y', status: 'failed', title: 'Never made it', error: 'Made-up error' }
    ]
    await loaded('clips', s)
    expect(cardNames().sort()).toEqual(['Never made it', 'Went through'])
    expect(card('Never made it').textContent).toContain('Posting failed')
    const d = await openDetails(userEvent.setup(), 'Never made it')
    expect(d.textContent).toContain('Posting failed')
    expect(d.textContent).toContain('Made-up error')
  })
})

describe('Campaigns', () => {
  const withExpected = (a: number | null, b: number | null) => {
    const s = world()
    s.campaigns = [{ id: 'id1', title: 'Made Up Show', source: 'vyro', status: 'joined', cpm: { youtube: 1 } }]
    s.expected = [a, b].map((v, i) => ({ account: `zz_${i}`, platform: 'youtube', median_views: 100, campaigns: [{ campaign: 'id1', need: 500000, need_assumed: true, expected_usd: v, reason: 'Made-up why.' }] }))
    return s
  }
  it('CA10 "No pay expected" only when every account expects 0', async () => {
    const { container } = await loaded('campaigns', withExpected(0, 0))
    expect(rows(container)[0].textContent).toContain('No pay expected')
    expect(rows(container)[0].textContent).toContain('Probably needs')
    cleanup()
    const r = await loaded('campaigns', withExpected(0, null))
    expect(rows(r.container)[0].textContent).not.toContain('No pay expected')
  })
  it('CA11 UX50 expected pay shows "~" per clip for the largest account', async () => {
    const { container } = await loaded('campaigns', withExpected(1.25, 3.5))
    expect(rows(container)[0].textContent).toContain('~$3.50/clip') // UX50
    expect(rows(container)[0].textContent).not.toContain('~$1.25') // CA11
    cleanup()
    const r = await loaded('campaigns', withExpected(0, 0))
    expect(rows(r.container)[0].textContent).toContain('$0/clip') // UX50
    expect(rows(r.container)[0].textContent).not.toContain('~$') // CA11
    expect(rows(r.container)[0].textContent).not.toContain('up to') // CA11
  })
  it('CA4 with neither expected nor paused and closed, a joined campaign is Joined, never Worked on', async () => {
    const s = world()
    delete s.campaigns![0].paused
    delete s.campaigns![0].closed
    const { container } = await loaded('campaigns', s)
    await userEvent.setup().click(chip('Standing', 'Joined'))
    expect(titles(container)).toEqual(['Made Up Show'])
    expect(chipN(chip('Standing', 'Worked on'))).toBe(0)
  })
})

describe('Research', () => {
  const taught = () => screen.getByRole('heading', { name: 'What our results taught' }).closest('section')!.textContent!
  const videos = () => screen.getByRole('heading', { name: 'Videos to learn from' }).closest('section')!.textContent!
  const open = async (research: RawStatus['research']) => {
    const s = world()
    s.research = research
    await loaded('research', s)
    await settled()
  }
  it('RE5 reference list: null could not be read, absent is not sent, empty is nothing yet', async () => {
    await open({ references: null, learned: [] })
    expect(videos()).toMatch(/could not read/i)
    cleanup()
    await open({ learned: [] })
    expect(videos()).toMatch(/does not send|not sent/i)
    expect(videos()).not.toMatch(/could not read/i)
    cleanup()
    await open({ references: [], learned: [] })
    expect(videos()).toMatch(/none|nothing|yet/i)
    expect(videos()).not.toMatch(/could not read|does not send/i)
  })
  it('RE5 lessons: null could not be read', async () => {
    await open({ learned: null, references: [] })
    expect(taught()).toMatch(/could not read/i)
  })
  it('RE5 lessons: an absent list is "not sent", not "could not read"', async () => {
    await open({ references: [] })
    expect(taught()).toMatch(/not sent|does not send/i)
    expect(taught()).not.toMatch(/could not read what it learned/i)
  })
  it('RE5 lessons: an empty list says there is nothing yet', async () => {
    const s = world()
    s.research = { learned: [], references: [] }
    s.posts = []
    await loaded('research', s)
    expect(taught()).toMatch(/nothing|none|no lessons|yet/i)
  })
  it('RE1 a number that is no count of views says Unknown, has no bar and stands last', async () => {
    await open({ references: [], learned: [
      { dimension: 'caption_preset', arm: 'losing', n: 9, views_mean: -2, value_mean_usd: 50 },
      { dimension: 'caption_preset', arm: 'winning', n: 9, views_mean: 4 }
    ] })
    const items = within(screen.getByRole('heading', { name: 'Caption style' }).parentElement!).getAllByRole('listitem')
    expect(items.map(i => i.textContent!.slice(0, 6).toLowerCase())).toEqual(['winnin', 'losing'])
    expect(items[1].textContent).toContain('Unknown')
    expect(items[1].textContent).not.toMatch(/\$|%|-2/)
    expect(items[1].querySelector('.dk-meter rect:not(.dk-meter-all)')?.getAttribute('width') ?? '0').toBe('0')
  })
})
