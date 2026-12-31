// @vitest-environment jsdom
// AU6, AU12 aligned with OB2, OB4, OB5, OB6, OB8: handleless one-click connect and sign-in flow.
// Written from docs/INVARIANTS.md and ship/PLAN.md rules only.
import * as fc from 'fast-check'
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, waitFor, within } from '@testing-library/react'
import {
  PLATFORMS, PLATFORM_NAME, choose, dialog, home, nameArb, passwordFields, press, prop, rowOf,
  rows, settle, text, toggle, withAccounts
} from './kit'

afterEach(cleanup)

function assertNoHandleOrPasswordInputs(d: HTMLElement) {
  expect(passwordFields()).toBe(0)
  expect(within(d).queryAllByRole('textbox')).toHaveLength(0)
  for (const inp of d.querySelectorAll('input')) {
    expect(inp.type).not.toBe('password')
    expect(`${inp.name} ${inp.placeholder} ${inp.getAttribute('aria-label') ?? ''}`).not.toMatch(
      /password|passcode|2fa|verification code|handle|channel/i
    )
  }
}

async function clickPlatform(user: any, d: HTMLElement, platform: typeof PLATFORMS[number]) {
  const btn = within(d).getByRole('button', { name: new RegExp(PLATFORM_NAME[platform], 'i') })
  await user.click(btn)
  await settle()
}

function expectVisiblePostingOff(handle: string) {
  const matchingRows = rows().filter(row => text(row).includes(handle))
  expect(matchingRows).toHaveLength(1)
  expect(text(matchingRows[0])).toMatch(/connected/i)
  expect(toggle(matchingRows[0]).getAttribute('aria-checked')).toBe('false')
}

describe('AU6 / OB2 / OB5 / OB6 Handleless connect and sign-in flow', () => {
  it('OB2/OB5/AU6 connecting a new account never asks for a handle, channel id, or password, opens the browser via account-signin-start, auto-detects sign-in, displays handle + Connected, and keeps posting off', async () => {
    const arb = fc.record({
      platform: fc.constantFrom(...PLATFORMS),
      handle: nameArb
    })
    await prop(arb, async a => {
      const { fake, user } = await home({}, withAccounts([{ platform: 'youtube', handle: 'zz_existing', state: 'connected' }]))
      fake.signinHandle = a.handle
      await press(user, /connect account/i)
      const d = dialog()!
      expect(d).toBeTruthy()
      assertNoHandleOrPasswordInputs(d)

      await clickPlatform(user, d, a.platform)

      expect(fake.of('account-add')).toHaveLength(0)
      expect(fake.of('account-signin-start')).toHaveLength(1)
      expect(fake.flags(fake.of('account-signin-start')[0].args)).toEqual({ platform: a.platform })
      assertNoHandleOrPasswordInputs(dialog()!)
      expect(text(dialog())).toMatch(/finish signing in|browser window open/i)

      await waitFor(() => {
        expect(fake.of('account-signin-status').length).toBeGreaterThanOrEqual(1)
        expect(text(dialog())).toMatch(/connected/i)
      }, { timeout: 3000 })

      const shown = text(dialog())
      expect(shown).toContain(a.platform === 'youtube' ? a.handle : `@${a.handle}`)
      expect(shown).toMatch(/posting off/i)
      assertNoHandleOrPasswordInputs(dialog()!)

      await press(user, /^done$/i, dialog()!)
      expectVisiblePostingOff(a.handle)
    }, 4)
  }, 60_000)

  it('OB2/AU6 while waiting there is NO Check now button, app polls status on its own, only Cancel is offered and really cancels at the bot', async () => {
    const { fake, user } = await home({}, withAccounts([{ platform: 'youtube', handle: 'zz_existing', state: 'connected' }]))
    fake.signinQueue.push({ status: 'waiting' }, { status: 'waiting' }, { status: 'waiting' }, { status: 'waiting' })
    await press(user, /connect account/i)
    const d = dialog()!
    await clickPlatform(user, d, 'instagram')
    expect(fake.of('account-signin-start')).toHaveLength(1)

    // OB2: NO Check now / Check sign-in button exists while waiting
    expect(within(dialog()!).queryByRole('button', { name: /check now|check sign-?in/i })).toBeNull()

    // While waiting, Cancel is the only dialog action button (aside from optional icon close button)
    const waitingButtons = within(dialog()!).getAllByRole('button').map(b => text(b)).filter(Boolean)
    const nonClose = waitingButtons.filter(label => !/^(close|×|x)$/i.test(label))
    expect(nonClose).toEqual(['Cancel'])

    // App polls account-signin-status by itself without any button click
    await waitFor(() => {
      expect(fake.of('account-signin-status').length).toBeGreaterThanOrEqual(2)
    }, { timeout: 4500 })

    // Clicking Cancel really calls account-signin-cancel --session <sid> at the bot
    const cancelBtn = within(dialog()!).getByRole('button', { name: /^cancel$/i })
    await user.click(cancelBtn)
    await settle()
    expect(fake.of('account-signin-cancel').length).toBeGreaterThanOrEqual(1)
    const cancelFlags = fake.flags(fake.of('account-signin-cancel')[0].args)
    expect(cancelFlags.session).toMatch(/^(si_|sig)/)
  })

  it('OB2 a stopped sign-in (closed, timeout, error, wrong_account) offers Try again and restarts sign-in on click', async () => {
    for (const stopped of [
      { status: 'closed', code: 'window_closed', error: 'Browser window was closed before sign-in finished.' },
      { status: 'timeout', code: 'timeout', error: 'Sign-in timed out after 10 minutes.' },
      { status: 'error', code: 'offline', error: 'No internet connection.' },
      { status: 'wrong_account', handle_seen: 'zz_other', expected_handle: 'zz_existing', error: 'Signed in as @zz_other, expected @zz_existing.' }
    ]) {
      const { fake, user } = await home({}, withAccounts([{ platform: 'youtube', handle: 'zz_existing', state: 'connected' }]))
      fake.signinQueue.push(stopped)
      await press(user, /connect account/i)
      await clickPlatform(user, dialog()!, 'tiktok')

      await waitFor(() => {
        expect(within(dialog()!).queryByRole('button', { name: /try again/i })).toBeTruthy()
      }, { timeout: 3000 })

      // Still no Check now button
      expect(within(dialog()!).queryByRole('button', { name: /check now|check sign-?in/i })).toBeNull()

      // Clicking Try again triggers a fresh account-signin-start
      const startsBefore = fake.of('account-signin-start').length
      fake.signinHandle = 'zz_retry_ok'
      await user.click(within(dialog()!).getByRole('button', { name: /try again/i }))
      await settle()
      expect(fake.of('account-signin-start').length).toBe(startsBefore + 1)
    }
  })

  it('OB2 multi-channel YouTube sign-in lets the user pick a channel in the app via account-signin-pick and keeps posting off', async () => {
    const { fake, user } = await home({}, withAccounts([{ platform: 'instagram', handle: 'zz_existing', state: 'connected' }]))
    fake.signinQueue.push({
      status: 'pick_channel',
      channels: [
        { channel_id: 'UC_madeup_1', handle: 'Studio One', title: 'Studio One' },
        { channel_id: 'UC_madeup_2', handle: 'Studio Two', title: 'Studio Two' }
      ]
    })
    await press(user, /connect account/i)
    await clickPlatform(user, dialog()!, 'youtube')

    await waitFor(() => {
      expect(text(dialog())).toContain('Studio Two')
    }, { timeout: 3000 })

    const pickBtn = within(dialog()!).getByRole('button', { name: /Studio Two/i })
    await user.click(pickBtn)
    await settle()

    expect(fake.of('account-add')).toHaveLength(0)
    expect(fake.of('account-signin-pick')).toHaveLength(1)
    expect(fake.flags(fake.of('account-signin-pick')[0].args)).toMatchObject({
      'channel-id': 'UC_madeup_2',
      handle: 'Studio Two'
    })
    expect(text(dialog())).toMatch(/connected/i)
    await press(user, /^done$/i, dialog()!)
    expectVisiblePostingOff('Studio Two')
  })

  it('OB6/AU6 Sign in again starts re-auth in one click via account-signin-start with --id (never account-add) and auto-detects connected', async () => {
    const arb = fc.record({
      platform: fc.constantFrom(...PLATFORMS),
      handle: nameArb,
      state: fc.constantFrom('sign_in_again', 'wrong_account', 'connected')
    })
    await prop(arb, async a => {
      const { fake, user } = await home({}, withAccounts([a]))
      const acc = fake.state.accounts[0]
      const r = rowOf(acc.id)!
      if (a.state === 'sign_in_again' || a.state === 'wrong_account') {
        await press(user, /^sign in again$/i, r)
      } else {
        await choose(user, r, 'Sign in again')
      }

      const d = dialog()!
      expect(d).toBeTruthy()
      assertNoHandleOrPasswordInputs(d)
      expect(fake.of('account-add')).toHaveLength(0)
      expect(fake.of('account-signin-start')).toHaveLength(1)
      expect(fake.flags(fake.of('account-signin-start')[0].args)).toEqual({ platform: a.platform, id: acc.id })

      await waitFor(() => {
        expect(fake.of('account-signin-status').length).toBeGreaterThanOrEqual(1)
        expect(text(dialog())).toMatch(/connected/i)
      }, { timeout: 3000 })
      expect(text(dialog())).toContain(a.platform === 'youtube' ? acc.handle : `@${acc.handle}`)
    }, 4)
  }, 60_000)

  it('OB6/OB8 wrong_account during re-auth says Wrong account, keeps posting off, and retries via Try again', async () => {
    const { fake, user } = await home({}, withAccounts([{ platform: 'tiktok', handle: 'zz_expected', state: 'sign_in_again', posting: false }]))
    const acc = fake.state.accounts[0]
    fake.signinQueue.push({ status: 'wrong_account', handle_seen: 'zz_other', expected_handle: 'zz_expected' })

    await press(user, /^sign in again$/i, rowOf(acc.id)!)
    await waitFor(() => {
      expect(text(dialog())).toMatch(/wrong account/i)
    }, { timeout: 3000 })

    expect(text(dialog())).toMatch(/posting stays off/i)
    expect(text(rowOf(acc.id))).toMatch(/wrong account/i)
    expect(toggle(rowOf(acc.id)).disabled).toBe(true)
    expect(toggle(rowOf(acc.id)).getAttribute('aria-checked')).toBe('false')

    await press(user, /try again/i, dialog()!)
    expect(fake.of('account-add')).toHaveLength(0)
    expect(fake.of('account-signin-start')).toHaveLength(2)
    expect(fake.flags(fake.of('account-signin-start')[1].args)).toEqual({ platform: 'tiktok', id: acc.id })

    await waitFor(() => {
      expect(text(dialog())).toMatch(/connected/i)
    }, { timeout: 3000 })
  })
})

describe('AU12 / OB4 / OB8 Connect failure, download progress, and retry semantics', () => {
  it('AU12/OB8 when account-signin-start fails, the dialog does NOT say a window was opened, creates no ghost account, shows the error, and retry calls account-signin-start only', async () => {
    const arb = fc.constantFrom(...PLATFORMS)
    await prop(arb, async platform => {
      const { fake, user } = await home({}, withAccounts([{ platform: 'youtube', handle: 'zz_existing', state: 'connected' }]))
      let starts = 0
      fake.answers['account-signin-start'] = (f: any, def: any) => {
        starts++
        if (starts === 1) return { ok: false, code: 'browser_failed', error: 'Made-up: could not open browser' }
        return def()
      }

      await press(user, /connect account/i)
      await clickPlatform(user, dialog()!, platform)

      expect(fake.of('account-add')).toHaveLength(0)
      expect(fake.of('account-signin-start')).toHaveLength(1)
      expect(rows()).toHaveLength(1)
      expect(text(rows()[0])).toContain('zz_existing')

      const errText = text(dialog())
      expect(errText).not.toMatch(/a window was opened|browser window open|finish signing in/i)
      expect(errText).toMatch(/could not open browser/i)

      await clickPlatform(user, dialog()!, platform)
      expect(fake.of('account-add')).toHaveLength(0)
      expect(fake.of('account-signin-start')).toHaveLength(2)
      expect(text(dialog())).toMatch(/finish signing in|browser window open/i)

      await waitFor(() => {
        expect(text(dialog())).toMatch(/connected/i)
      }, { timeout: 3000 })
    }, 3)
  }, 60_000)

  it('OB2/OB8 closing the browser window before sign-in finishes creates no ghost account and offers Try again', async () => {
    const { fake, user } = await home({}, withAccounts([{ platform: 'youtube', handle: 'zz_existing', state: 'connected' }]))
    fake.signinQueue.push({
      status: 'closed',
      error: 'Browser window closed before sign-in finished.',
      code: 'window_closed'
    })

    await press(user, /connect account/i)
    await clickPlatform(user, dialog()!, 'instagram')

    await waitFor(() => {
      expect(text(dialog())).toMatch(/closed before sign-in/i)
    }, { timeout: 3000 })

    expect(rows()).toHaveLength(1)
    expect(text(rows()[0])).toContain('zz_existing')
    expect(text(dialog())).not.toMatch(/browser window open/i)

    await press(user, /try again/i, dialog()!)
    expect(fake.of('account-add')).toHaveLength(0)
    expect(fake.of('account-signin-start')).toHaveLength(2)
  })

  it('OB4 one-time Chromium download shows progress bar without claiming the window is open, then connects', async () => {
    const { fake, user } = await home({}, withAccounts([{ platform: 'youtube', handle: 'zz_existing', state: 'connected' }]))
    fake.answers['account-signin-start'] = (f: any, def: any) => ({
      ...def(),
      status: 'downloading_browser',
      browser_ready: false,
      detail: 'Downloading Chromium (one-time)...'
    })
    fake.signinQueue.push(
      { status: 'downloading_browser', progress_pct: 42, detail: 'Downloading Chromium (one-time)...' },
      { status: 'connected' }
    )

    await press(user, /connect account/i)
    await clickPlatform(user, dialog()!, 'tiktok')

    const bar = within(dialog()!).getByRole('progressbar')
    expect(bar).toBeTruthy()
    expect(text(dialog())).not.toMatch(/browser window open/i)

    await waitFor(() => {
      expect(within(dialog()!).getByRole('progressbar').getAttribute('aria-valuenow')).toBe('42')
    }, { timeout: 3000 })

    await waitFor(() => {
      expect(text(dialog())).toMatch(/connected/i)
    }, { timeout: 3000 })
  })
})
