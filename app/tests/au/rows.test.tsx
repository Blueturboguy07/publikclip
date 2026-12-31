// @vitest-environment jsdom
// AU1, AU2: what one account row on Home shows. Expected values come from the rule text.
import * as fc from 'fast-check'
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, within } from '@testing-library/react'
import { PLATFORM_NAME, PLATFORMS, STATE_WORD, STATES, accountsArb, cell, choose, dialog, home, menu, moreButton, nameArb, prop, rowOf, rows, text, toggle, withAccounts } from './kit'

afterEach(cleanup)
const count = (v: number | null) => v === null ? 'Unknown' : v.toLocaleString('en-US')
const MAIN: Record<string, string[]> = { connected: [], sign_in_again: ['Sign in again'], wrong_account: ['Sign in again'], paused: ['Resume'], blocked: [], not_connected: ['Connect'] }
const mainButtons = (row: HTMLElement) => within(row).getAllByRole('button').filter(b => b !== moreButton(row) && b.getAttribute('role') !== 'switch' && !b.closest('[role="menu"]')).map(b => text(b))

describe('AU1', () => {
  it('AU1 every row shows its platform, name, state word, views, posts today, a switch and at most the one button its state calls for', async () => {
    await prop(accountsArb(1, 4), async list => {
      await home({}, withAccounts(list))
      const all = rows()
      expect(all.length).toBe(list.length)
      list.forEach((a, i) => {
        const row = all[i]
        expect(text(row)).toContain(a.handle)
        expect(text(row)).toContain(PLATFORM_NAME[a.platform])
        expect(cell(row, 'State')).toBe(STATE_WORD[a.state])
        expect(cell(row, 'Views')).toBe(count(a.views))
        expect(cell(row, 'Today')).toBe(count(a.posts_today))
        expect(toggle(row)).toBeTruthy()
        expect(mainButtons(row)).toEqual(MAIN[a.state])
        expect(row.querySelector('svg')).toBeTruthy()
      })
    }, 12)
  }, 120_000)

  it('AU1 the three platform marks differ, and one platform always has the same mark', async () => {
    const two = PLATFORMS.flatMap(p => [{ platform: p, handle: `zz_${p}_one`, state: 'connected' }, { platform: p, handle: `zz_${p}_two`, state: 'paused' }])
    await home({}, withAccounts(two))
    const marks = rows().map(r => r.querySelector('svg')!.innerHTML)
    expect([marks[0] === marks[1], marks[2] === marks[3], marks[4] === marks[5]]).toEqual([true, true, true])
    expect(new Set(marks).size).toBe(3)
  })

  it('AU1 the menu holds Disconnect for every state, and Sign in again when connected, paused or blocked', async () => {
    await prop(fc.tuple(fc.constantFrom(...STATES), fc.constantFrom(...PLATFORMS)), async ([state, platform]) => {
      const { user } = await home({}, withAccounts([{ platform, handle: 'zz_menu', state }]))
      const items = await menu(user, rows()[0])
      expect(items).toContain('Disconnect')
      expect(items.includes('Sign in again')).toBe(['connected', 'paused', 'blocked'].includes(state))
      if (state === 'connected') expect(items).toContain('Pause')
      expect(items).not.toContain('Resume')
      expect(items).not.toContain('Connect')
    }, 12)
  }, 90_000)

  it('AU1 the menu works with the keyboard: Enter opens it, arrows move, Escape closes it and gives focus back', async () => {
    const { user } = await home({}, withAccounts([{ platform: 'instagram', handle: 'zz_keys', state: 'connected' }]))
    const row = rows()[0]
    moreButton(row).focus()
    await user.keyboard('{Enter}')
    const items = () => [...row.querySelectorAll('[role="menuitem"]')]
    expect(items().map(i => text(i))).toEqual([
      'Pause',
      'Sign in again',
      'Update username',
      'Use another account',
      'Disconnect'
    ])
    expect(document.activeElement).toBe(items()[0])
    await user.keyboard('{ArrowDown}')
    expect(document.activeElement).toBe(items()[1])
    await user.keyboard('{ArrowDown}')
    expect(document.activeElement).toBe(items()[2])
    await user.keyboard('{ArrowDown}')
    expect(document.activeElement).toBe(items()[3])
    await user.keyboard('{ArrowDown}')
    expect(document.activeElement).toBe(items()[4])
    await user.keyboard('{ArrowDown}')
    expect(document.activeElement).toBe(items()[0])
    await user.keyboard('{ArrowUp}')
    expect(document.activeElement).toBe(items()[4])
    await user.keyboard('{Escape}')
    expect(items().length).toBe(0)
    expect(document.activeElement).toBe(moreButton(row))
  })

  it('AU1 Pause and Resume each change that one account and show the new state', async () => {
    const { fake, user } = await home({}, withAccounts([{ platform: 'youtube', handle: 'zz_one', state: 'connected' }, { platform: 'tiktok', handle: 'zz_two', state: 'connected' }]))
    const [first, second] = fake.state.accounts.map((a: any) => a.id)
    await choose(user, rowOf(second), 'Pause')
    expect(fake.of('account-set')).toHaveLength(1)
    expect(fake.flags(fake.of('account-set')[0].args)).toMatchObject({ id: second, active: 'false' })
    expect(fake.flags(fake.of('account-set')[0].args).posting).not.toBe('true')
    expect(cell(rowOf(second), 'State')).toBe('Paused')
    expect(cell(rowOf(first), 'State')).toBe('Connected')
    await user.click(within(rowOf(second)).getByRole('button', { name: 'Resume' }))
    await new Promise(r => setTimeout(r, 40))
    expect(fake.flags(fake.of('account-set')[1].args)).toMatchObject({ id: second, active: 'true' })
    expect(fake.flags(fake.of('account-set')[1].args).posting).not.toBe('true')
    expect(cell(rowOf(second), 'State')).toBe('Connected')
    expect(fake.state.accounts.map((a: any) => a.posting)).toEqual([false, false])
  })
})

describe('AU2', () => {
  const stored = fc.record({ platform: fc.constantFrom(...PLATFORMS), bare: nameArb, ats: fc.integer({ min: 0, max: 2 }) })
    .filter(a => a.platform !== 'youtube' || a.ats <= 1) // the bot stores what the person typed
  const words = (el: Element | null) => {
    if (!el) return ''
    const out: string[] = []
    const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT)
    let cur: Node | null
    while ((cur = w.nextNode())) {
      const s = cur.textContent?.trim()
      if (s) out.push(s)
    }
    return out.join(' ')
  }
  const leading = (s: string, bare: string) => [...s.matchAll(new RegExp(`(@*)${bare}(?![0-9A-Za-z_])`, 'g'))].map(m => m[1].length)

  it('AU2 Instagram and TikTok names carry exactly one @ in the row, its labels and both confirmations; YouTube never gets a second', async () => {
    await prop(stored, async a => {
      const raw = '@'.repeat(a.ats) + a.bare
      const { user } = await home({}, withAccounts([{ platform: a.platform, handle: raw, state: 'connected' }]))
      const good = (s: string) => {
        const found = leading(s, a.bare)
        expect(found.length).toBeGreaterThan(0)
        for (const n of found) {
          if (a.platform === 'youtube') expect(n).toBeLessThanOrEqual(1)
          else expect(n).toBe(1)
        }
      }
      const row = rows()[0]
      good(words(row))
      good(toggle(row).getAttribute('aria-label') ?? '')
      good(moreButton(row).getAttribute('aria-label') ?? '')
      await choose(user, row, 'Disconnect')
      good(words(dialog()) + ' ' + (dialog()!.getAttribute('aria-label') ?? ''))
      await user.keyboard('{Escape}')
      await user.click(toggle(rows()[0]))
      await new Promise(r => setTimeout(r, 30))
      good(words(dialog()))
    }, 12)
  }, 120_000)
})

describe('AU1 Pause and Resume keep posting state', () => {
  it('AU1 pausing and resuming an account that was posting brings it back to posting without silent loss', async () => {
    await prop(fc.record({ platform: fc.constantFrom(...PLATFORMS), handle: nameArb, posting: fc.boolean() }), async a => {
      const { fake, user } = await home({}, withAccounts([{ platform: a.platform, handle: a.handle, state: 'connected', active: true, posting: a.posting }]))
      const id = fake.state.accounts[0].id
      expect(toggle(rowOf(id)).getAttribute('aria-checked')).toBe(String(a.posting))
      await choose(user, rowOf(id), 'Pause')
      expect(cell(rowOf(id), 'State')).toBe('Paused')
      await user.click(within(rowOf(id)).getByRole('button', { name: 'Resume' }))
      await new Promise(r => setTimeout(r, 30))
      expect(cell(rowOf(id), 'State')).toBe('Connected')
      expect(fake.state.accounts[0].posting).toBe(a.posting)
      expect(toggle(rowOf(id)).getAttribute('aria-checked')).toBe(String(a.posting))
    }, 10)
  }, 90_000)
})

describe('AU12 remote-only account state', () => {
  it('AU12 an account only the remote bot knows is Unknown unless its stop reason names sign-in', async () => {
    const kind = fc.constantFrom('none', 'waiting', 'paused_reason', 'login_required')
    await prop(fc.record({ handle: nameArb, kind }), async ({ handle, kind }) => {
      const now = new Date(Date.now() - 2 * 60_000).toISOString()
      const plan =
        kind === 'none' ? { account: handle, platform: 'youtube', action: 'would_post' }
          : kind === 'waiting' ? { account: handle, platform: 'youtube', reason: 'no pacing slot', next_slot_at: new Date(Date.now() + 30 * 60_000).toISOString() }
            : kind === 'paused_reason' ? { account: handle, platform: 'youtube', reason: 'PAUSE file present' }
              : { account: handle, platform: 'youtube', reason: 'login_required' }
      const remote = {
        time: now,
        loop: { alive: true },
        paused: false,
        blocks: kind === 'login_required' ? [{ account: handle, kind: 'login_required', since: now }] : [],
        muted: [],
        needs_you: kind === 'login_required' ? [{ account: handle, code: 'login_required', since: now }] : [],
        posts: [],
        recent_posts: [],
        post_plan: [plan],
        accounts: [{ account: handle, platform: 'youtube', handle }]
      }
      await home({ bot: { installed: false, running: null, pid: null, posting_on: false }, remote })
      const row = rowOf(handle)
      expect(cell(row, 'State')).toBe(kind === 'login_required' ? 'Sign in' : 'Unknown')
    }, 10)
  }, 90_000)
})
