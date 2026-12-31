// @vitest-environment jsdom
// OB1-OB8 user journeys & click-count assertions (non-overlapping with connect.test.tsx and onboarding-empty.test.tsx).
// Written from ship/PLAN.md section C and relaunch/PLAN.md.
import fs from 'node:fs'
import path from 'node:path'
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, screen, waitFor, within } from '@testing-library/react'
import {
  PLATFORMS, PLATFORM_NAME, STATE_WORD, cell, dialog, home, open, passwordFields, press, rowOf,
  rows, settle, tab, text, withAccounts
} from './kit'

afterEach(cleanup)

const FORBIDDEN_SECRETS = [
  'ZzPass!948271SecretPw',
  '839204719',
  'zz.testperson.9482@example.invalid',
  'zz_sess_tok_9f8e7d6c5b4a3210'
]

function assertZeroSecretsInBridge(fake: any) {
  const dump = JSON.stringify({ calls: fake.calls, other: fake.other })
  for (const secret of FORBIDDEN_SECRETS) {
    expect(dump).not.toContain(secret)
  }
}

describe('OB1/OB2 Click-count limits from ship/PLAN.md', () => {
  it('OB1 first start to connecting each platform takes 1 click in the app (fails if > 1 click)', async () => {
    for (const platform of PLATFORMS) {
      const { fake, user } = await open({
        accounts: [],
        setup: { has_gemini_key: false, onboarded: false },
        publik: { signed_in: true, balance_micros: 5000000, api_url: 'https://publik.example' }
      })
      fake.signinHandle = `zz_first_${platform}`

      let clicks = 0
      const btn = screen.getByRole('button', { name: new RegExp(PLATFORM_NAME[platform], 'i') })
      await user.click(btn)
      clicks += 1
      await settle()

      // PLAN.md OB2: 1 click in the app opens the sign-in flow immediately
      expect(clicks).toBeLessThanOrEqual(1)
      expect(fake.of('account-signin-start')).toHaveLength(1)
      expect(fake.flags(fake.of('account-signin-start')[0].args).platform).toBe(platform)
      expect(passwordFields()).toBe(0)
      assertZeroSecretsInBridge(fake)
    }
  })

  it('OB1 first start to starting a video takes 1 click (never blocked by accounts)', async () => {
    const { fake, user } = await open({
      accounts: [],
      setup: { has_gemini_key: false, onboarded: false },
      publik: { signed_in: true, balance_micros: 5000000, api_url: 'https://publik.example' }
    })

    let clicks = 0
    const pickBtn = screen.getByRole('button', { name: /pick video|choose video|open video/i })
    await user.click(pickBtn)
    clicks += 1
    await settle()

    // PLAN.md OB1: starting a video from first start must be <= 1 click and never blocked
    expect(clicks).toBeLessThanOrEqual(1)
    expect(fake.other.some((c: any) => c.cmd === 'pick_video' || c.cmd === 'plugin:dialog|open')).toBe(true)
  })

  it('OB3 re-authenticating a sign_in_again account on Home takes 1 click', async () => {
    const { fake, user } = await home({}, withAccounts([
      { platform: 'instagram', handle: 'zz_expired_ig', state: 'sign_in_again', posting: false }
    ]))
    const acc = fake.state.accounts[0]
    const r = rowOf(acc.id)!

    let clicks = 0
    await user.click(within(r).getByRole('button', { name: /^sign in again$/i }))
    clicks += 1
    await settle()

    expect(clicks).toBeLessThanOrEqual(1)
    expect(fake.of('account-signin-start')).toHaveLength(1)
    expect(fake.flags(fake.of('account-signin-start')[0].args)).toMatchObject({
      platform: 'instagram',
      id: acc.id
    })
  })
})

describe('OB2/OB3/OB5/OB6 Multi-account, duplicate handle, restart, and halfway journeys', () => {
  it('OB6 connecting two accounts on one platform shows both rows with posting off; connecting the same handle twice keeps 1 row', async () => {
    const { fake, user } = await home({}, withAccounts([
      { platform: 'youtube', handle: 'zz_yt_one', state: 'connected', posting: false }
    ]))
    expect(rows()).toHaveLength(1)

    // Connect a second distinct YouTube account
    fake.signinHandle = 'zz_yt_two'
    await press(user, /connect account/i)
    await user.click(within(dialog()!).getByRole('button', { name: /youtube/i }))
    await waitFor(() => {
      expect(text(dialog())).toMatch(/connected/i)
    }, { timeout: 3000 })
    const doneBtn = within(dialog()!).queryByRole('button', { name: /^done$/i })
    if (doneBtn) { await user.click(doneBtn); await settle() }

    expect(fake.state.accounts).toHaveLength(2)
    expect(fake.state.accounts.every((a: any) => a.posting === false)).toBe(true)

    // Connect the SAME handle again -> deduplicated, still 2 accounts total (not 3)
    fake.signinHandle = 'zz_yt_two'
    await press(user, /connect account/i)
    await user.click(within(dialog()!).getByRole('button', { name: /youtube/i }))
    await waitFor(() => {
      expect(text(dialog())).toMatch(/connected/i)
    }, { timeout: 3000 })

    expect(fake.state.accounts).toHaveLength(2)
    expect(fake.state.accounts.every((a: any) => a.posting === false)).toBe(true)
    assertZeroSecretsInBridge(fake)
  })

  it('OB3 app restart keeps connected account connected without re-asking; session ended shows Sign in and reconnects in 1 click', async () => {
    const saved = [{ platform: 'tiktok', handle: 'zz_restart_tt', state: 'connected', posting: false }]

    // Run 1: app opens with connected account
    const run1 = await home({}, withAccounts(saved))
    expect(rows()).toHaveLength(1)
    expect(cell(rows()[0], 'State')).toBe(STATE_WORD.connected)
    expect(run1.fake.of('account-signin-start')).toHaveLength(0)

    // Run 2: full app restart (cleanup + fresh module import) with same persisted connected account
    const run2 = await home({}, withAccounts(saved))
    expect(rows()).toHaveLength(1)
    expect(cell(rows()[0], 'State')).toBe(STATE_WORD.connected)
    expect(run2.fake.of('account-signin-start')).toHaveLength(0)

    // Run 3: platform ended the session -> status returns sign_in_again
    const run3 = await home({}, withAccounts([{ ...saved[0], state: 'sign_in_again' }]))
    expect(cell(rows()[0], 'State')).toBe(STATE_WORD.sign_in_again)
    const reBtn = within(rows()[0]).getByRole('button', { name: /^sign in again$/i })
    expect(reBtn).toBeTruthy()
    await run3.user.click(reBtn)
    await settle()
    expect(run3.fake.of('account-signin-start')).toHaveLength(1)
  })

  it('OB1/OB2 person stops halfway on first start (skips or cancels) and comes back tomorrow without losing progress or blocking editor', async () => {
    // Day 1: fresh first start -> person connects 1 YouTube account, then leaves before connecting other platforms
    const day1 = await open({
      accounts: [],
      setup: { has_gemini_key: false, onboarded: false },
      publik: { signed_in: true, balance_micros: 5000000, api_url: 'https://publik.example' }
    })
    day1.fake.signinHandle = 'zz_halfway_yt'
    await day1.user.click(screen.getByRole('button', { name: /youtube/i }))
    await waitFor(() => {
      expect(day1.fake.state.accounts).toHaveLength(1)
    }, { timeout: 3000 })
    const savedSnapshot = day1.fake.state.accounts.map((a: any) => ({ ...a }))

    // Day 2: person reopens the app -> already connected YouTube account is present with posting off, Studio/Editor never blocked
    const day2 = await home({ setup: { has_gemini_key: false, onboarded: true } }, withAccounts(savedSnapshot))
    expect(rows()).toHaveLength(1)
    expect(text(rows()[0])).toContain('zz_halfway_yt')
    expect(cell(rows()[0], 'State')).toBe(STATE_WORD.connected)
    expect(tab('Studio')).toBeTruthy()
  })

  it('OB4/OB8 captcha, 2FA, and no-internet details show plainly with Cancel while waiting and Try again on error, never password inputs', async () => {
    // Waiting on 2FA / captcha shows bot detail and Cancel only (no Check now, no password/code field)
    const { fake, user } = await home({}, withAccounts([{ platform: 'youtube', handle: 'zz_existing', state: 'connected' }]))
    fake.signinQueue.push(
      { status: 'waiting', detail: 'Complete the security check in the browser window.' },
      { status: 'waiting', detail: 'Complete the security check in the browser window.' }
    )
    await press(user, /connect account/i)
    await user.click(within(dialog()!).getByRole('button', { name: /instagram/i }))

    await waitFor(() => {
      expect(text(dialog())).toMatch(/security check/i)
    }, { timeout: 3000 })
    expect(passwordFields()).toBe(0)
    expect(within(dialog()!).queryAllByRole('textbox')).toHaveLength(0)
    expect(within(dialog()!).queryByRole('button', { name: /check now|check sign-?in/i })).toBeNull()
    expect(within(dialog()!).getByRole('button', { name: /^cancel$/i })).toBeTruthy()

    // Cancel sends account-signin-cancel
    await user.click(within(dialog()!).getByRole('button', { name: /^cancel$/i }))
    await settle()
    expect(fake.of('account-signin-cancel').length).toBeGreaterThanOrEqual(1)

    // No internet error ends clearly with Try again
    fake.signinQueue.push({ status: 'error', code: 'offline', error: 'No internet connection. Check your connection and try again.' })
    await press(user, /connect account/i)
    await user.click(within(dialog()!).getByRole('button', { name: /tiktok/i }))
    await waitFor(() => {
      expect(text(dialog())).toMatch(/no internet/i)
      expect(within(dialog()!).queryByRole('button', { name: /try again/i })).toBeTruthy()
    }, { timeout: 3000 })
    assertZeroSecretsInBridge(fake)
  })
})

describe('OB7 App repo AGENTS.md concise guide check', () => {
  it('OB7 AGENTS.md explains the agent path in under 40 lines', () => {
    const agentsPath = path.resolve(__dirname, '..', '..', '..', 'AGENTS.md')
    expect(fs.existsSync(agentsPath)).toBe(true)
    const lines = fs.readFileSync(agentsPath, 'utf8').split(/\r?\n/)
    // Ignore trailing blank line from POSIX newline
    const count = lines[lines.length - 1] === '' ? lines.length - 1 : lines.length
    expect(count).toBeLessThan(40)
  })
})
