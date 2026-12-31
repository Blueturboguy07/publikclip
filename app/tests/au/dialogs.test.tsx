// @vitest-environment jsdom
// AU3, AU4, AU5, AU12 (--purge): Disconnect confirmation, first-time posting confirmation, posting safety.
// Written from docs/INVARIANTS.md rule text only.
import * as fc from 'fast-check'
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, within } from '@testing-library/react'
import {
  PLATFORM_NAME, PLATFORMS, STATES, accountsArb, choose, clickOutside, dialog, header, home, inDialog,
  nameArb, posting, press, prop, rowOf, rows, settle, text, toggle, withAccounts
} from './kit'

afterEach(cleanup)

describe('AU3 Disconnect confirmation and AU12 --purge', () => {
  it('AU3 clicking Disconnect opens a dialog naming account and platform; Escape, Cancel, or click outside never calls account-remove', async () => {
    const arb = fc.record({
      platform: fc.constantFrom(...PLATFORMS),
      handle: nameArb,
      state: fc.constantFrom(...STATES),
      dismiss: fc.constantFrom('escape', 'cancel', 'outside')
    })
    await prop(arb, async a => {
      const { fake, user } = await home({}, withAccounts([{ platform: a.platform, handle: a.handle, state: a.state }]))
      await choose(user, rows()[0], 'Disconnect')
      expect(fake.of('account-remove')).toHaveLength(0)
      const d = dialog()
      expect(d).toBeTruthy()
      const body = text(d)
      expect(body).toContain(a.handle)
      expect(body).toContain(PLATFORM_NAME[a.platform])
      if (a.dismiss === 'escape') {
        await user.keyboard('{Escape}')
        await settle()
      } else if (a.dismiss === 'cancel') {
        await press(user, /cancel/i, d!)
      } else {
        await clickOutside()
      }
      expect(dialog()).toBeNull()
      expect(fake.of('account-remove')).toHaveLength(0)
    }, 10)
  }, 120_000)

  it('AU3 AU12 confirming Disconnect calls account-remove with --purge if and only if the purge box was ticked', async () => {
    const arb = fc.record({
      platform: fc.constantFrom(...PLATFORMS),
      handle: nameArb,
      purge: fc.boolean()
    })
    await prop(arb, async a => {
      const { fake, user } = await home({}, withAccounts([{ platform: a.platform, handle: a.handle, state: 'connected' }]))
      const id = fake.state.accounts[0].id
      await choose(user, rowOf(id), 'Disconnect')
      const d = dialog()!
      expect(d).toBeTruthy()
      const box = within(d).queryByRole('checkbox') as HTMLInputElement | null
      expect(box).toBeTruthy()
      expect(box!.checked).toBe(false)
      if (a.purge) {
        await user.click(box!)
        await settle()
      }
      await press(user, /disconnect/i, d)
      expect(fake.of('account-remove')).toHaveLength(1)
      const flags = fake.flags(fake.of('account-remove')[0].args)
      expect(flags.id).toBe(id)
      expect(Boolean(flags.purge)).toBe(a.purge)
    }, 10)
  }, 120_000)
})

describe('AU4 First-time posting confirmation', () => {
  it('AU4 turning posting on from 0 posting accounts opens a confirmation naming every account to post to; cancel sends nothing, confirm sends --posting true', async () => {
    const arb = fc.uniqueArray(
      fc.record({ platform: fc.constantFrom(...PLATFORMS), handle: nameArb }),
      { minLength: 1, maxLength: 3, selector: a => a.handle }
    )
    await prop(arb, async list => {
      const { fake, user } = await home({}, withAccounts(list.map(a => ({ ...a, state: 'connected', posting: false }))))
      const firstId = fake.state.accounts[0].id
      await user.click(toggle(rowOf(firstId)))
      await settle()
      expect(posting(fake)).toHaveLength(0)
      const d = dialog()
      expect(d).toBeTruthy()
      expect(text(d)).toContain(list[0].handle)
      expect(text(d)).toContain(PLATFORM_NAME[list[0].platform])

      // Cancel must leave posting off and send no --posting true
      await press(user, /cancel/i, d!)
      expect(dialog()).toBeNull()
      expect(posting(fake)).toHaveLength(0)

      // Retry and confirm
      await user.click(toggle(rowOf(firstId)))
      await settle()
      const d2 = dialog()!
      expect(d2).toBeTruthy()
      const confirmBtn = within(d2).getAllByRole('button').find(b => text(b).length > 1 && !/cancel|close/i.test(text(b)))!
      await user.click(confirmBtn)
      await settle()
      expect(posting(fake)).toHaveLength(1)
      expect(fake.flags(posting(fake)[0].args).id).toBe(firstId)
      expect(fake.flags(posting(fake)[0].args).posting).toBe('true')
    }, 8)
  }, 120_000)

  it('AU4 turning posting off until 0 accounts have posting on and turning it on again asks for confirmation again', async () => {
    const { fake, user } = await home({}, withAccounts([{ platform: 'youtube', handle: 'zz_reconfirm', state: 'connected', posting: false }]))
    const id = fake.state.accounts[0].id
    // First turn on -> confirm
    await user.click(toggle(rowOf(id)))
    await settle()
    expect(dialog()).toBeTruthy()
    const confirmBtn = inDialog().getAllByRole('button').find(b => text(b).length > 1 && !/cancel|close/i.test(text(b)))!
    await user.click(confirmBtn)
    await settle()
    expect(fake.state.accounts[0].posting).toBe(true)

    // Turn off -> 0 accounts now have posting on
    await user.click(toggle(rowOf(id)))
    await settle()
    expect(fake.state.accounts[0].posting).toBe(false)

    // Turn on again while 0 accounts have posting on -> AU4 requires confirmation dialog again
    const before = posting(fake).length
    await user.click(toggle(rowOf(id)))
    await settle()
    expect(dialog()).toBeTruthy()
    expect(posting(fake)).toHaveLength(before)
  })

  it('AU4 clicking Start with unconfirmed posting accounts opens confirmation naming every posting account before calling bot-start', async () => {
    const arb = fc.uniqueArray(
      fc.record({ platform: fc.constantFrom(...PLATFORMS), handle: nameArb }),
      { minLength: 1, maxLength: 3, selector: a => a.handle }
    )
    await prop(arb, async list => {
      const { fake, user } = await home(
        { bot: { installed: true, running: false, pid: null, posting_on: true } },
        withAccounts(list.map(a => ({ ...a, state: 'connected', posting: true })))
      )
      await press(user, 'Start posting bot', header()!) // R2
      expect(fake.of('bot-start')).toHaveLength(0)
      const d = dialog()
      expect(d).toBeTruthy()
      const body = text(d)
      for (const a of list) {
        expect(body).toContain(a.handle)
        expect(body).toContain(PLATFORM_NAME[a.platform])
      }
      await press(user, /cancel/i, d!)
      expect(fake.of('bot-start')).toHaveLength(0)

      await press(user, 'Start posting bot', header()!) // R2
      const d2 = dialog()!
      const confirmBtn = within(d2).getAllByRole('button').find(b => text(b).length > 1 && !/cancel|close/i.test(text(b)))!
      await user.click(confirmBtn)
      await settle()
      expect(fake.of('bot-start')).toHaveLength(1)
    }, 8)
  }, 120_000)
})

describe('AU5 Posting safety and wrong_account', () => {
  const BLOCKED_STATES = ['wrong_account', 'not_connected', 'sign_in_again', 'blocked'] as const

  it('AU5 blocked/unready states disable the posting switch and never send account-set; wrong_account is always treated as posting=false even with stale true', async () => {
    const arb = fc.record({
      platform: fc.constantFrom(...PLATFORMS),
      handle: nameArb,
      state: fc.constantFrom(...BLOCKED_STATES),
      stalePosting: fc.boolean()
    })
    await prop(arb, async a => {
      const { fake, user } = await home({}, withAccounts([{ platform: a.platform, handle: a.handle, state: a.state, posting: a.stalePosting }]))
      const sw = toggle(rows()[0])
      expect(sw.disabled).toBe(true)
      if (a.state === 'wrong_account') {
        expect(sw.getAttribute('aria-checked')).toBe('false')
      }
      await user.click(sw)
      await settle()
      expect(fake.of('account-set')).toHaveLength(0)
    }, 12)
  }, 120_000)

  it('AU5 R2 wrong_account with stale posting=true cannot show Start posting bot alone and is excluded when Start posting bot checks posting accounts', async () => {
    // R2 + AU5: with only a wrong_account (even with stale posting=true), no connected account can post so Start posting bot is not shown
    await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      withAccounts([{ platform: 'instagram', handle: 'zz_wrong_stale', state: 'wrong_account', posting: true }])
    )
    expect(toggle(rows()[0]).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rows()[0]).disabled).toBe(true)
    expect(within(header()!).queryByRole('button', { name: 'Start posting bot' })).toBeNull() // R2

    // AU5 + R2 + UX6: alongside a connected account, Start posting bot is shown and excludes zz_wrong_stale from confirmation
    const { fake, user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      withAccounts([
        { platform: 'instagram', handle: 'zz_wrong_stale', state: 'wrong_account', posting: true },
        { platform: 'youtube', handle: 'zz_ready_ok', state: 'connected', posting: false }
      ])
    )
    await press(user, 'Start posting bot', header()!) // R2
    if (dialog()) {
      expect(text(dialog())).not.toContain('zz_wrong_stale') // AU5
      expect(text(dialog())).toContain('zz_ready_ok') // UX6
    } else {
      expect(fake.of('bot-start')).toHaveLength(1)
    }
  })
})
