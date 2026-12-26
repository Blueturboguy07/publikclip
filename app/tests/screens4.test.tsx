// @vitest-environment jsdom
// The last rule text on the screens: saved data, Try again, new status fields, older status files.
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
import { bot, failed, ok, resetFakes } from './fakes'
import { show } from './harness'
import { world } from './world'

beforeEach(() => { resetFakes(); localStorage.clear() })
afterEach(() => { cleanup(); vi.restoreAllMocks() })

type Name = 'home' | 'clips' | 'campaigns' | 'research'
const ALL: Name[] = ['home', 'clips', 'campaigns', 'research']
const DOWN = 'Made-up: the line is down'
const at = (min: number) => new Date(Date.now() - min * 60_000).toISOString()
const settled = () => act(async () => { await new Promise(r => setTimeout(r, 100)) })
const open = async (name: Name, s: RawStatus = world()) => {
  bot.read.mockResolvedValue(ok(s))
  const r = show(name)
  await screen.findByText(/Bot reported/)
  await settled()
  return r
}
const body = () => document.body.textContent!
const dialog = () => document.querySelector<HTMLDialogElement>('dialog[open]')
const offline = async (name: Name) => {
  bot.read.mockResolvedValue(failed(DOWN))
  show(name)
  await settled()
}

describe('OS2 saved data', () => {
  const KEPT: Record<Name, string> = { home: '$41.25', clips: 'Held clip', campaigns: 'Made Up Show', research: 'Strong reference' }
  it.each(ALL)('OS2 BR1 %s: after a restart without a line, the last read is shown with age, reason and Try again', async name => {
    const s = world()
    s.time = at(90)
    await open(name, s)
    cleanup()
    await offline(name)
    expect(body()).toContain(KEPT[name])
    expect(body()).toContain(DOWN)
    expect(body()).toContain('Showing the last read')
    expect(body()).toContain('1 h ago')
    bot.read.mockResolvedValue(ok(world()))
    await userEvent.setup().click(screen.getByRole('button', { name: 'Try again' }))
    await settled()
    expect(body()).not.toContain(DOWN)
    expect(body()).toContain('2 min ago')
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
  })
  it('BR1 the saved status is the one that was read', async () => {
    const s = world()
    await open('home', s)
    expect(JSON.parse(localStorage.getItem('desk.last')!)).toEqual(JSON.parse(JSON.stringify(s)))
    expect(localStorage.getItem('desk.readable')).toBe('1')
  })
  it.each(['{half', '[1]', '"words"', 'null', '7'])('BR1 damaged saved data (%s): the reason and Try again, no made-up figure', async bad => {
    localStorage.setItem('desk.readable', '1')
    localStorage.setItem('desk.last', bad)
    await offline('home')
    expect(body()).toContain(DOWN)
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy()
    expect(body()).not.toContain('$')
  })
  it('BR1 a computer that cannot save still shows what it reads', async () => {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('full') })
    await open('home')
    expect(body()).toContain('$41.25')
  })
  it('OS2 OP11 a quiet bot that cannot be read is named as unreadable, not as gone quiet', async () => {
    const s = world()
    s.time = at(90)
    await open('home', s)
    expect(body()).toContain('The bot has gone quiet')
    cleanup()
    await offline('home')
    expect(body()).toContain('The bot cannot be read right now')
    expect(body()).not.toContain('The bot has gone quiet')
    cleanup()
    bot.read.mockReturnValue(new Promise(() => {}))
    show('home')
    await settled()
    expect(body()).not.toContain('The bot cannot be read right now')
    expect(body()).not.toContain('The bot has gone quiet')
    expect(body()).not.toContain('Nothing right now')
    expect(body()).toContain('Reading')
  })
})

describe('older status files', () => {
  const old = (): RawStatus => ({
    time: at(2), loop: { alive: true }, paused: false,
    earnings: { paid_usd: 0, views: 12, posts: 1, tracked: 1 },
    recent_posts: [{ id: 1, account: 'zz_alpha', platform: 'youtube', campaign: 'Made Up Show', posted_at: at(50), submission: 'submitted' }],
    post_plan: [{ account: 'zz_alpha', platform: 'youtube', reason: 'zq reason' }]
  })
  it.each(ALL)('OP2 %s opens on a status file without any of the newer fields', async name => {
    await open(name, old())
    expect(screen.getByRole('button', { name: 'Home' })).toBeTruthy()
    expect(body()).not.toMatch(/NaN|undefined|\[object/)
  })
  it('OP2 Home says unknown, not 0, for what an old status file does not hold', async () => {
    await open('home', old())
    const money = screen.getByLabelText('Money')
    expect(within(money).getByText('Approved').parentElement!.textContent).toContain('Unknown')
    expect(within(money).getByText('Our estimate').parentElement!.textContent).toContain('Unknown')
    expect(body()).not.toContain('with warm-ups')
    expect(body()).not.toContain('Nothing right now')
  })
})

describe('new fields on the screens', () => {
  it('CL5 Home draws views with warm-ups only when known and different', async () => {
    for (const [sent, drawn] of [[98_765, true], [12_000, false], [null, false]] as const) {
      const s = world()
      s.earnings!.views_with_warmups = sent
      s.accounts = [{ account: 'zz_alpha', views: 111 }, { account: 'zz_beta', views: 222 }]
      await open('home', s)
      expect(body().includes('with warm-ups')).toBe(drawn)
      if (drawn) expect(body()).toContain('98,765')
      cleanup()
    }
  })
  it('CL5 Clips draws it at "All accounts", and nothing added up when not sent', async () => {
    const make = (sent: number | undefined) => {
      const s = world()
      s.earnings!.views_with_warmups = sent
      s.accounts = [{ account: 'zz_alpha', views: 111 }, { account: 'zz_beta', views: 222 }]
      return s
    }
    const all = () => within(screen.getByRole('group', { name: 'Account' })).getByRole('button', { name: /^All/ }).textContent!
    await open('clips', make(98_765))
    expect(all()).toContain('98,765')
    cleanup()
    await open('clips', make(undefined))
    expect(all()).not.toContain('333')
  })
  it('OP19 the post dialog says the approved amount, or Unknown for an approved post without one', async () => {
    for (const [net, want] of [[12.5, '$12.50'], [null, 'Unknown']] as const) {
      const s = world()
      s.posts = [{ id: 1, account: 'zz_alpha', platform: 'youtube', title: 'Net clip', submission: 'approved', posted_at: at(20), views: 9, need: 5, est_usd: 1, net_usd: net }]
      s.recent_posts = s.posts
      s.stored_clips = []
      const { container } = await open('clips', s)
      await userEvent.setup().click(within(container.querySelector<HTMLElement>('ul.dk-rows')!).getByRole('button'))
      expect(dialog()!.textContent).toContain('Approved for this post')
      const label = within(dialog()!).getByText('Approved for this post')
      expect(label.parentElement!.textContent).toContain(want)
      cleanup()
    }
  })
  it('OP10 with nothing about next posts, the column goes and one line says so', async () => {
    const s = world()
    s.post_plan = [{ account: 'zz_alpha', platform: 'youtube', reason: 'outside active hours' }]
    await open('home', s)
    expect(body()).toContain('Next posts are unknown')
    cleanup()
    // alpha has a null time, beta a row with nothing in it at all
    s.post_plan = [{ account: 'zz_alpha', platform: 'youtube', next_slot_at: null }, { account: 'zz_beta', platform: 'youtube' }]
    await open('home', s)
    expect(body()).toContain('Not set yet')
    expect(body()).not.toContain('Next posts are unknown')
    expect(body()).toContain('No reason given')
  })
  it('OP3 "No posts waiting" and "minimum unknown for" are said in words', async () => {
    const s = world()
    s.posts = []
    await open('home', s)
    expect(body()).toContain('No posts waiting')
    cleanup()
    s.posts = [1, 2].map(id => ({ id, account: 'zz_alpha', submission: 'submitted', views: 10, need: null, est_payable_usd: 3, posted_at: at(id) }))
    await open('home', s)
    expect(body()).toContain('~$6.00')
    expect(body()).toContain('minimum unknown for 2')
  })
})

describe('OS9', () => {
  it.each(['clips', 'campaigns', 'research'] as const)('OS9 %s on a computer that never read: reason and Try again on top', async name => {
    bot.read.mockResolvedValue({ ok: false, error: 'gh_missing', message: DOWN })
    show(name)
    await settled()
    expect(body()).toContain(DOWN)
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy()
  })
})
