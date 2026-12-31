// @vitest-environment jsdom
// Home as written at 0c8f854: OP3 and OP12 (pending only), OP8 ("Unknown" today), OP11 (a check the bot could not make).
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
import { bot, ok, resetFakes } from './fakes'
import { show } from './harness'
import { world } from './world'

beforeEach(() => { resetFakes(); localStorage.clear() })
afterEach(cleanup)

const home = async (s: object) => {
  cleanup()
  localStorage.clear()
  bot.read.mockResolvedValue(ok(s as RawStatus))
  show('home')
  await screen.findByText(/Bot reported/)
  await act(async () => { await new Promise(r => setTimeout(r, 30)) })
}
const at = (min: number) => new Date(Date.now() - min * 60_000).toISOString()
const fig = (name: string) => within(screen.getByLabelText('Money')).getByText(name).parentElement!.textContent!.slice(name.length)
const lane = (account: string) => screen.getAllByText(account)[0].closest('[data-account-id], li')!.textContent!
const needs = () => screen.getByRole('heading', { name: /^Needs you/ }).closest('section')!.textContent!
const quiet = (more: object) => ({
  time: at(1), loop: { alive: true }, paused: false, blocks: [], muted: [], needs_you: [], errors: [],
  posts: [], recent_posts: [], stored_clips: [], post_plan: [{ account: 'zz_alpha' }, { account: 'zz_beta' }], posts_today: {}, ...more
})
const post = (id: number, submission: string, est: number, more: object = {}) => ({ id, account: 'zz_alpha', platform: 'youtube', title: `Made title ${id}`, posted_at: at(100 * id), submission, views: 100, need: 10, est_usd: est, ...more })

describe('OP3 on Home', () => {
  it('OP3 an approved, a paid and a settled post add nothing to "Our estimate"', async () => {
    const posts = [post(1, 'submitted', 3), post(2, 'approved', 55), post(3, 'paid', 70), post(4, 'submitted', 11, { net_usd: 4 }), post(5, 'submitted', 13, { paid_usd: 4 })]
    await home(quiet({ posts, recent_posts: posts }))
    expect(fig('Our estimate')).toMatch(/^~\$3\.001 post has enough views/)
    expect(fig('Our estimate')).not.toContain('unknown')
  })
  it('OP3 with only approved posts no post waits', async () => {
    const posts = [post(1, 'approved', 55)]
    await home(quiet({ posts, recent_posts: posts }))
    expect(fig('Our estimate')).toContain('No posts waiting')
    expect(fig('Our estimate')).not.toContain('55')
  })
  it('OP12 the dialog of an approved post shows no estimate', async () => {
    const posts = [post(1, 'approved', 55)]
    await home(quiet({ posts, recent_posts: posts }))
    await userEvent.setup().click(document.querySelector('.dk-tile')!)
    const d = document.querySelector('dialog[open]')!.textContent!
    expect(d).not.toContain('$55')
    expect(d).not.toContain('Our estimate')
  })
})

const todayOf = (account: string) => {
  const row = screen.getAllByText(account)[0].closest('[data-account-id], li')!
  const label = [...row.querySelectorAll('.acc-m-label')].find(el => el.textContent?.trim() === 'Today')
  return label!.parentElement!.querySelector('.acc-val')!.textContent!.trim()
}

describe('OP8 on Home', () => {
  it('OP8 without the table every account says "Unknown" and no number "today"', async () => {
    for (const posts_today of [null, undefined, 7]) {
      await home(quiet({ posts_today }))
      for (const a of ['zz_alpha', 'zz_beta']) {
        expect(todayOf(a)).toBe('Unknown')
        expect(lane(a)).not.toMatch(/\d today|Unknown today/)
      }
    }
  })
  it('OP8 an account named with null is "Unknown", one not named is 0', async () => {
    await home(quiet({ posts_today: { zz_alpha: null } }))
    expect(todayOf('zz_alpha')).toBe('Unknown')
    expect(lane('zz_alpha')).not.toMatch(/\d today/)
    expect(todayOf('zz_beta')).toBe('0')
  })
})

const UNKNOWN = 'Unknown whether an account is stopped'

describe('OP11 on Home', () => {
  const cases: [string, object][] = [
    ['blocks null', { blocks: null }], ['muted null', { muted: null }], ['blocks absent', { blocks: undefined }],
    ['muted absent', { muted: undefined }], ['needs_you null', { needs_you: null }]
  ]
  for (const [name, more] of cases) {
    it(`OP11 ${name}: says it is unknown, never "Nothing right now"`, async () => {
      await home(quiet(more))
      expect(needs()).toContain(UNKNOWN)
      expect(document.body.textContent).not.toContain('Nothing right now')
    })
    it(`OP11 ${name}: the known entries are still shown`, async () => {
      await home(quiet({ paused: true, errors: ['no space left on device'], ...more }))
      expect(needs()).toContain(UNKNOWN)
      expect(needs()).toContain('The disk of the PC is full')
      expect(needs()).toMatch(/paused/i)
    })
  }
  it('OP11 all checks made and nothing stopped: "Nothing right now" and no unknown line, also without needs_you', async () => {
    for (const more of [{}, { needs_you: undefined }]) {
      await home(quiet(more))
      expect(needs()).toContain('Nothing right now')
      expect(document.body.textContent).not.toContain(UNKNOWN)
    }
  })
  it('OP11 the made-up world, fully checked, has no unknown line', async () => {
    await home(world())
    expect(document.body.textContent).not.toContain(UNKNOWN)
  })
})
