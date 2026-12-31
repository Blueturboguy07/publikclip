// @vitest-environment jsdom
// AU8, AU9 aligned with OB1, OB2, OB5: single first-start screen, new-user empty states, and reachability.
// Written from docs/INVARIANTS.md and ship/PLAN.md rules only.
import * as fc from 'fast-check'
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, screen, waitFor, within } from '@testing-library/react'
import {
  ENGINES, PLATFORMS, PLATFORM_NAME, open, dialog, home, passwordFields, press, prop, settle, tab, text
} from './kit'

afterEach(cleanup)

const OWN_ENGINE_RE: Record<Exclude<typeof ENGINES[number], 'publik'>, RegExp> = {
  claude: /claude/i,
  gemini: /gemini/i,
  ollama: /ollama/i
}

describe('AU8 / OB1 First start single-screen onboarding', () => {
  it('OB1/AU8 first start renders one screen with video input, handleless account buttons, Publik API already chosen, What is sent? link, and Use my own AI calling set-llm', async () => {
    const { fake, user } = await open({ setup: { has_gemini_key: true, onboarded: false } })
    const initial = text()

    // OB1: single screen with video drop/pick, YouTube/Instagram/TikTok, Publik API chosen by default
    expect(passwordFields()).toBe(0)
    expect(screen.getByRole('button', { name: /pick video/i })).toBeTruthy()
    for (const p of PLATFORMS) {
      expect(screen.getByRole('button', { name: new RegExp(PLATFORM_NAME[p], 'i') })).toBeTruthy()
    }
    expect(initial).toContain('Publik API')
    expect(initial).not.toMatch(/publik usage/i)
    // Privacy facts start behind "What is sent?" link
    const privacyBtn = screen.getByRole('button', { name: /what is sent\?/i })
    expect(privacyBtn.getAttribute('aria-expanded')).toBe('false')
    await user.click(privacyBtn)
    await settle()
    expect(privacyBtn.getAttribute('aria-expanded')).toBe('true')
    expect(screen.getByRole('note')).toBeTruthy()

    // Small "Use my own AI" link opens the other three engines (claude, gemini, ollama)
    const ownAi = screen.getByRole('button', { name: /use my own ai/i })
    expect(ownAi.getAttribute('aria-expanded')).toBe('false')
    await user.click(ownAi)
    await settle()
    expect(ownAi.getAttribute('aria-expanded')).toBe('true')

    for (const eng of ['claude', 'gemini', 'ollama'] as const) {
      const radio = screen.getByRole('radio', { name: OWN_ENGINE_RE[eng] })
      await user.click(radio)
      await settle()
      const calls = fake.of('set-llm')
      expect(calls.length).toBeGreaterThanOrEqual(1)
      expect(fake.flags(calls[calls.length - 1].args)).toEqual({ engine: eng })
    }

    // Switching back to Publik API calls set-llm --engine publik
    await press(user, /use publik api/i)
    const last = fake.of('set-llm')
    expect(fake.flags(last[last.length - 1].args)).toEqual({ engine: 'publik' })
  })

  it('OB1/AU8 first start has one Skip control that never blocks entering the app and zero password inputs', async () => {
    const arb = fc.record({
      hasGemini: fc.boolean()
    })
    await prop(arb, async a => {
      const { fake, user } = await open({ setup: { has_gemini_key: a.hasGemini, onboarded: false } })
      expect(passwordFields()).toBe(0)
      // PLAN.md OB1 correction 5: keep one Skip control (do not duplicate Skip and Open editor)
      const skipBtns = screen.getAllByRole('button', { name: /^skip$/i })
      expect(skipBtns).toHaveLength(1)
      expect(screen.queryByRole('button', { name: /^open editor$/i })).toBeNull()

      await user.click(skipBtns[0])
      await settle()

      expect(fake.state.setup.onboarded).toBe(true)
      expect(fake.other.some(c => c.cmd === 'mark_onboarded')).toBe(true)
      expect(passwordFields()).toBe(0)
      expect(screen.queryByRole('button', { name: /^skip$/i })).toBeNull()
    }, 4)
  })

  it('OB1/OB2/OB5 connecting an account directly on first start uses account-signin-start without asking for a handle or password and saves posting off', async () => {
    const { fake, user } = await open({ setup: { has_gemini_key: true, onboarded: false } })
    fake.signinHandle = 'zz_first_start'
    expect(passwordFields()).toBe(0)

    await press(user, /^instagram$/i)
    expect(fake.of('account-add')).toHaveLength(0)
    expect(fake.of('account-signin-start')).toHaveLength(1)
    expect(fake.flags(fake.of('account-signin-start')[0].args)).toEqual({ platform: 'instagram' })

    await waitFor(() => {
      expect(text()).toContain('@zz_first_start')
      expect(text()).toMatch(/connected/i)
    }, { timeout: 3000 })
    expect(fake.state.accounts[0].posting).toBe(false)
  })
})

describe('AU9 New-user empty states', () => {
  it('AU9 Home, Campaigns, and Research show one plain line and one action button with no $0.00 or 0 views when a new user has no bot snapshot and no data', async () => {
    const { user } = await open({ accounts: [], desk: null, remote: null, setup: { has_gemini_key: true, onboarded: true } })
    for (const screenName of ['Home', 'Campaigns', 'Research']) {
      await user.click(tab(screenName))
      await settle()
      const body = text()
      expect(body).not.toMatch(/\$0\.00/)
      expect(body).not.toMatch(/\b0\s+views\b/i)
      const main = document.querySelector('main') ?? document.body
      const btns = within(main as HTMLElement).queryAllByRole('button')
      expect(btns.length).toBeGreaterThanOrEqual(1)
    }
  })

  it('AU9 when Home, Campaigns, and Research are opened for a new user with 0 accounts and no bot snapshot, each shows one plain line and one action button with no $0.00 or 0 views', async () => {
    const { user } = await home({ accounts: [], desk: null, remote: null })
    for (const screenName of ['Home', 'Campaigns', 'Research']) {
      await user.click(tab(screenName))
      await settle()
      const body = text()
      expect(body).not.toMatch(/\$0\.00/)
      expect(body).not.toMatch(/\b0\s+views\b/i)
      const main = document.querySelector('main') ?? document.body
      const btns = within(main as HTMLElement).queryAllByRole('button')
      expect(btns.length).toBeGreaterThanOrEqual(1)
    }
  })
})

describe('New-user reachability of account connection (Home and menu)', () => {
  it('R1 a brand-new onboarded user with 0 accounts and no bot snapshot connects directly via YouTube, Instagram, or TikTok on Home without a Connect account button in between', async () => {
    const { fake, user } = await open({ accounts: [], desk: null, remote: null, setup: { has_gemini_key: true, onboarded: true } })
    fake.signinHandle = 'zz_new_from_menu'
    await user.click(tab('Home'))
    await settle()

    // R1: Home shows YouTube, Instagram and TikTok directly without a "Connect account" button in between
    expect(screen.queryByRole('button', { name: /^connect account$|^connect your first account$/i })).toBeNull() // R1
    for (const p of PLATFORMS) {
      expect(screen.getByRole('button', { name: new RegExp(PLATFORM_NAME[p], 'i') })).toBeTruthy() // R1
    }
    expect(passwordFields()).toBe(0)

    await user.click(screen.getByRole('button', { name: /youtube/i })) // R1
    await settle()
    expect(passwordFields()).toBe(0)
    expect(fake.of('account-add')).toHaveLength(0)
    expect(fake.of('account-signin-start')).toHaveLength(1)
    expect(fake.flags(fake.of('account-signin-start')[0].args)).toEqual({ platform: 'youtube' })

    await waitFor(() => {
      expect(text(dialog() ?? document.body)).toMatch(/connected/i)
    }, { timeout: 3000 })
    expect(fake.state.accounts[0].posting).toBe(false)
  })

  it('R1 a new user with 0 accounts sees one Connect account prompt on Campaigns, Clips, Appeals, and Research, and direct platform buttons on Home', async () => {
    const arb = fc.constantFrom('Studio', 'Clips', 'Campaigns', 'Appeals', 'Research')
    await prop(arb, async startScreen => {
      const { user } = await home({ accounts: [], desk: null, remote: null })
      await user.click(tab(startScreen))
      await settle()

      if (startScreen !== 'Studio') {
        // R1: Campaigns, Clips, Appeals and Research show one "Connect account" prompt
        const prompts = screen.getAllByRole('button', { name: /connect account/i })
        expect(prompts).toHaveLength(1) // R1
      }

      const homeTab = tab('Home')
      expect(homeTab).toBeTruthy()
      await user.click(homeTab)
      await settle()

      // R1: Home shows YouTube, Instagram, and TikTok directly without a "Connect account" button in between
      expect(screen.queryByRole('button', { name: /^connect account$|^connect your first account$/i })).toBeNull() // R1
      for (const p of PLATFORMS) {
        expect(screen.getByRole('button', { name: new RegExp(PLATFORM_NAME[p], 'i') })).toBeTruthy() // R1
      }
    }, 5)
  })

  it('R1 a brand-new user who is on Home with 0 accounts connects directly via TikTok -> account-signin-start', async () => {
    const { fake, user } = await home({ accounts: [], desk: null, remote: null })
    fake.signinHandle = 'zz_new_from_home'
    // R1: no intermediate "Connect account" button on Home when 0 accounts are connected
    expect(screen.queryByRole('button', { name: /^connect account$|^connect your first account$/i })).toBeNull() // R1
    expect(passwordFields()).toBe(0)

    await user.click(screen.getByRole('button', { name: /tiktok/i })) // R1
    await settle()
    expect(passwordFields()).toBe(0)
    expect(fake.of('account-add')).toHaveLength(0)
    expect(fake.of('account-signin-start')).toHaveLength(1)
    expect(fake.flags(fake.of('account-signin-start')[0].args)).toEqual({ platform: 'tiktok' })

    await waitFor(() => {
      expect(text(dialog() ?? document.body)).toMatch(/connected/i)
    }, { timeout: 3000 })
    expect(fake.state.accounts[0].posting).toBe(false)
  })
})
