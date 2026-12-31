// @vitest-environment jsdom
// Independent example and screen tests for UX500 through UX508 (docs/INVARIANTS.md).
// Tests real rendered screens (<App />, Home, Clips > Payouts, Onboarding, Settings, Accounts)
// and public helpers from src/desk/payouts.ts. Never modifies product code.
import { act, cleanup, fireEvent, screen, within } from '@testing-library/react'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  PAYOUT_SITE_ORDER,
  PAYOUT_SITE_SPECS,
  fmtPayoutAmount,
  fmtShortfall,
  totalClaimableUsd
} from '../src/desk/payouts'
import type { MarketplaceConnection, MarketplaceEarningsResult, PayoutRow } from '../src/types'
import { dialog, open, settle, tab, text, withAccounts } from './au/kit'
import { atMinutesAgo, goTab, installUxBBridge, makeBaseDesk } from './ux-b-kit'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function makePayoutRow(
  marketplace: (typeof PAYOUT_SITE_ORDER)[number],
  overrides: Partial<PayoutRow> = {}
): PayoutRow {
  const spec = PAYOUT_SITE_SPECS[marketplace]
  return {
    marketplace,
    label: spec.label,
    payout_url: spec.url,
    history_url: spec.history_url,
    settings_url: spec.settings_url,
    checked_on: spec.checked_on,
    url_confirmed: spec.url_confirmed,
    min_confirmed: spec.min_confirmed,
    button_confirmed: spec.button_confirmed,
    button_label: spec.button_label,
    cadence_note: spec.cadence_note,
    fee_note: spec.fee_note,
    setup_note: spec.setup_note,
    timing_note: spec.timing_note,
    sync_supported: marketplace === 'clipster' || marketplace === 'vyro' || marketplace === 'contentrewards',
    has_signin: true,
    connection_status: 'connected',
    new_clips_enabled: true,
    read: true,
    last_synced_at: atMinutesAgo(5),
    ready_to_claim_usd: 0,
    shortfall_usd: null,
    waiting_usd: 0,
    waiting_reason: null,
    waiting_until: null,
    paid_out_usd: 0,
    min_payout_usd: spec.min_payout_usd,
    requirement: null,
    can_claim: false,
    visible: true,
    ...overrides
  }
}

function makeEarnings(
  payouts: PayoutRow[],
  overrides: Partial<MarketplaceEarningsResult> = {}
): MarketplaceEarningsResult {
  return {
    ok: true,
    total: 0,
    approved: 0,
    paid: 0,
    pending: 0,
    rejected: 0,
    accrued_gross_usd: 0,
    accrued_net_usd: 0,
    paid_usd: 0,
    by_marketplace: {},
    submissions: [],
    payouts,
    claimable_usd: totalClaimableUsd(payouts),
    ...overrides
  }
}

interface MountPayoutOpts {
  payouts?: PayoutRow[]
  connections?: MarketplaceConnection[]
  deskOverrides?: Record<string, unknown>
  botState?: Partial<{ installed: boolean; running: boolean; pid: number | null; posting_on: boolean }>
  setup?: { has_gemini_key: boolean; onboarded: boolean }
  accounts?: Array<Record<string, unknown>>
  syncHandler?: () => unknown
  onboarded?: boolean
  otherComputer?: Record<string, unknown> | null
  topicsText?: string
  startOn?: 'Home' | 'Payouts' | 'Settings' | 'Onboarding'
}

async function mountPayoutApp(opts: MountPayoutOpts = {}) {
  const payoutCalls: Array<{ marketplace: string; payouts?: boolean; accounts?: boolean }> = []
  const openerCalls: Array<unknown> = []
  const earningsCalls: number[] = []
  const topicsSetCalls: string[] = []
  let currentEarnings = makeEarnings(opts.payouts ?? [])
  let bridgeHandle!: ReturnType<typeof installUxBBridge>

  const windowOpenSpy = vi.spyOn(window, 'open').mockImplementation(() => null)

  const run = await open(
    {
      bot: { installed: true, running: true, pid: 1234, posting_on: true, ...(opts.botState ?? {}) },
      setup: opts.setup ?? { has_gemini_key: true, onboarded: opts.onboarded ?? true }
    },
    fake => {
      if (opts.accounts) {
        withAccounts(opts.accounts)(fake)
      } else {
        withAccounts([
          { id: 'yt_1', platform: 'youtube', handle: 'alpha_channel', state: 'connected', active: true, posting: true }
        ])(fake)
      }

      const visiblePayouts = (opts.payouts ?? []).filter(r => r.visible)
      const claimable = totalClaimableUsd(visiblePayouts)
      fake.state.desk = makeBaseDesk({
        payouts: { claimable_usd: claimable, sites: visiblePayouts },
        ...(opts.deskOverrides ?? {})
      } as Record<string, unknown>)

      bridgeHandle = installUxBBridge(fake, {
        connections: opts.connections ?? [
          { marketplace: 'clipster', status: 'connected', last_checked_at: atMinutesAgo(5) },
          { marketplace: 'vyro', status: 'connected', last_checked_at: atMinutesAgo(5) },
          { marketplace: 'contentrewards', status: 'connected', last_checked_at: atMinutesAgo(5) }
        ],
        marketplaceEarnings: currentEarnings as unknown as Record<string, unknown>
      })

      fake.answers['marketplace_earnings'] = () => {
        earningsCalls.push(Date.now())
        return currentEarnings
      }

      fake.answers['marketplace_sync'] = () => {
        if (opts.syncHandler) return opts.syncHandler()
        return { ok: true, sync_results: {}, earnings: currentEarnings }
      }

      fake.answers['connect_marketplace'] = (args: { marketplace: string; payouts?: boolean; accounts?: boolean }) => {
        payoutCalls.push({ marketplace: args?.marketplace, payouts: args?.payouts, accounts: args?.accounts })
        return null
      }

      fake.answers['plugin:opener|open_url'] = (args: unknown) => {
        openerCalls.push(args)
        return null
      }

      fake.answers['setup-state'] = () => ({
        ok: true,
        home: '/tmp/autoclip',
        stage: 'ready',
        ready: true,
        llm: 'publik',
        browser_ready: true,
        bot: { running: true, pid: 1234 },
        accounts: [],
        limits: {},
        marketplaces: [],
        appeals: { mode: 'ask', about: '' },
        profit: { profile: 'max', enabled: true },
        topics: {
          preferred: (opts.topicsText ?? 'gaming, podcasts').split(',').map(s => s.trim()).filter(Boolean),
          lanes: [],
          by_account: {}
        },
        next: { stage: 'ready', ready: true, human_required: false, summary: 'Ready', done: [] },
        tools: []
      })

      fake.answers['topics-set'] = (fl: Record<string, string>) => {
        const raw = fl.topics ?? ''
        topicsSetCalls.push(raw)
        return { ok: true, topics: { preferred: raw.split(',').map(s => s.trim()).filter(Boolean), lanes: [], by_account: {} } }
      }

      if (opts.otherComputer !== undefined) {
        fake.answers['other-computer-status'] = () => opts.otherComputer
      }
    }
  )

  await settle(60)
  if (opts.startOn === 'Home') {
    await goTab(run.user, 'Home')
    await settle(60)
  } else if (opts.startOn === 'Payouts') {
    await goTab(run.user, 'Clips')
    await settle(40)
    const payoutsSubtab = screen.getByRole('button', { name: /^Payouts/i })
    await run.user.click(payoutsSubtab)
    await settle(60)
  } else if (opts.startOn === 'Settings') {
    const settingsBtn = screen.getByRole('button', { name: /^Settings$/i })
    await run.user.click(settingsBtn)
    await settle(60)
  }

  return {
    ...run,
    payoutCalls,
    openerCalls,
    windowOpenSpy,
    earningsCalls,
    topicsSetCalls,
    setEarnings(next: MarketplaceEarningsResult) {
      currentEarnings = next
    },
    emitTauriEvent: bridgeHandle.emitTauriEvent
  }
}

// ===========================================================================
// UX500: Visible payout rows, sort order, empty state, and switched-off sites
// ===========================================================================

describe('UX500: Visible payout rows and sort order', () => {
  it('UX500 renders only sites with sign-in or money, sorted claimable-first, and keeps switched-off site claimable', async () => {
    const payouts = [
      makePayoutRow('clipster', {
        ready_to_claim_usd: 20,
        shortfall_usd: 30,
        requirement: '$20.00 of $50.00 ($30.00 short)',
        can_claim: false,
        waiting_usd: 5,
        paid_out_usd: 100
      }),
      makePayoutRow('vyro', {
        ready_to_claim_usd: 15,
        can_claim: true
      }),
      makePayoutRow('contentrewards', {
        new_clips_enabled: false,
        ready_to_claim_usd: 12,
        can_claim: true
      }),
      makePayoutRow('promotefun', {
        has_signin: false,
        connection_status: 'not_connected',
        read: false,
        ready_to_claim_usd: null,
        waiting_usd: null,
        paid_out_usd: null,
        can_claim: false,
        visible: false
      }),
      makePayoutRow('tryshoot', {
        has_signin: false,
        connection_status: 'not_connected',
        read: false,
        ready_to_claim_usd: null,
        waiting_usd: null,
        paid_out_usd: null,
        can_claim: false,
        visible: false
      })
    ]

    await mountPayoutApp({ payouts, startOn: 'Payouts' })

    expect(screen.queryByText('Promote.fun')).toBeNull()
    expect(screen.queryByText('TryShoot')).toBeNull()

    const cards = [...document.querySelectorAll<HTMLElement>('.po-card')]
    expect(cards.length).toBe(3)
    expect(text(cards[0])).toContain('Vyro')
    expect(text(cards[1])).toContain('Content Rewards')
    expect(text(cards[2])).toContain('Clipster')

    // Switched-off site (Content Rewards) still has a live Claim button
    expect(within(cards[1]).getByRole('button', { name: /^Claim$/i })).toBeTruthy()
  })

  it('UX500 shows empty panel with Connect platforms when no site has sign-in or money', async () => {
    await mountPayoutApp({
      payouts: [],
      connections: [],
      startOn: 'Payouts'
    })
    expect(screen.getByRole('button', { name: /Connect platforms/i })).toBeTruthy()
    expect(document.querySelectorAll('.po-card').length).toBe(0)
  })
})

// ===========================================================================
// UX501: Honest numbers, unread != $0, estimates excluded, failed sync keeps age
// ===========================================================================

describe('UX501: Honest numbers, unread never zero, estimates excluded, failed sync keeps age', () => {
  it('UX501 renders unread balances as Not read yet (never $0) and excludes estimates from claimable total', async () => {
    expect(fmtPayoutAmount(null, false)).toBe('Not read yet')
    expect(fmtPayoutAmount(0, false)).toBe('Not read yet')
    expect(fmtPayoutAmount(null, true)).toBe('Not read yet')
    expect(fmtPayoutAmount(0, true)).toBe('$0.00')

    const payouts = [
      makePayoutRow('clipster', {
        read: false,
        last_synced_at: null,
        ready_to_claim_usd: null,
        waiting_usd: null,
        paid_out_usd: null,
        can_claim: false
      })
    ]

    await mountPayoutApp({
      payouts,
      deskOverrides: {
        earnings: { paid_usd: 0, est_usd: 88.5 },
        money: { est_usd: 88.5, paid_usd: 0 }
      },
      startOn: 'Payouts'
    })

    const card = document.querySelector<HTMLElement>('.po-card')!
    expect(text(card)).toContain('Not read yet')
    expect(text(card)).not.toMatch(/\$0(\.00)?\b/)
    expect(text(card)).not.toContain('$88.50')
  })

  it('UX501 failed sync keeps last known numbers with their age and says it failed', async () => {
    const payouts = [
      makePayoutRow('vyro', {
        read: true,
        last_synced_at: atMinutesAgo(12),
        ready_to_claim_usd: 27.5,
        waiting_usd: 4.25,
        paid_out_usd: 60.0,
        can_claim: true
      })
    ]

    const { user } = await mountPayoutApp({
      payouts,
      syncHandler: () => ({
        ok: false,
        error: 'Network timeout while syncing Vyro',
        sync_results: { vyro: { ok: false, error: 'Network timeout' } },
        earnings: makeEarnings(payouts)
      }),
      startOn: 'Payouts'
    })

    const syncBtn = screen.getByRole('button', { name: /Sync payouts/i })
    await user.click(syncBtn)
    await settle(60)

    const bodyText = text(document.body)
    expect(bodyText).toContain('$27.50')
    expect(bodyText).toMatch(/Read 12 min ago|12m ago/i)
    expect(bodyText).toMatch(/failed|timeout|could not|error/i)
  })

  it('UX501 per-site sync failure inside sync_results keeps last known numbers with age and says it failed', async () => {
    const payouts = [
      makePayoutRow('vyro', {
        read: true,
        last_synced_at: atMinutesAgo(15),
        ready_to_claim_usd: 31.25,
        waiting_usd: 0,
        paid_out_usd: 40.0,
        can_claim: true
      })
    ]

    const { user } = await mountPayoutApp({
      payouts,
      syncHandler: () => ({
        ok: true,
        sync_results: { vyro: { ok: false, error: 'Vyro API returned 500' } },
        earnings: makeEarnings(payouts)
      }),
      startOn: 'Payouts'
    })

    await user.click(screen.getByRole('button', { name: /Sync payouts/i }))
    await settle(60)

    const bodyText = text(document.body)
    expect(bodyText).toContain('$31.25')
    expect(bodyText).toMatch(/Read 15 min ago|15m ago/i)
    expect(bodyText).toMatch(/failed|500|could not|error/i)
  })
})

// ===========================================================================
// UX502: Claimable predicate, requirements, waiting detail, single primary button
// ===========================================================================

describe('UX502: Claimable predicate, requirements, waiting detail, primary button rule', () => {
  it('UX502 enforces single primary .dk-btn-main on top claimable row and non-primary Open payouts below min', async () => {
    const payouts = [
      makePayoutRow('vyro', {
        ready_to_claim_usd: 22.0,
        can_claim: true,
        waiting_usd: 6.5,
        waiting_reason: 'review',
        waiting_until: '2026-12-30'
      }),
      makePayoutRow('contentrewards', {
        ready_to_claim_usd: 14.0,
        can_claim: true
      }),
      makePayoutRow('clipster', {
        ready_to_claim_usd: 12.34,
        shortfall_usd: 37.66,
        requirement: '$12.34 of $50.00 ($37.66 short)',
        can_claim: false
      })
    ]

    await mountPayoutApp({ payouts, startOn: 'Payouts' })

    const cards = [...document.querySelectorAll<HTMLElement>('.po-card')]
    expect(cards.length).toBe(3)

    // Top claimable row (Vyro): Claim + single primary .dk-btn-main
    const vyroBtn = within(cards[0]).getByRole('button', { name: /^Claim$/i })
    expect(vyroBtn.classList.contains('dk-btn-main')).toBe(true)
    expect(text(cards[0])).toMatch(/review/i)

    // Second claimable row (Content Rewards): Claim, NOT primary
    const crBtn = within(cards[1]).getByRole('button', { name: /^Claim$/i })
    expect(crBtn.classList.contains('dk-btn-main')).toBe(false)

    // Below minimum row (Clipster): Open payouts (NOT Claim), NOT primary, shows exact shortfall
    const clipBtn = within(cards[2]).getByRole('button', { name: /^Open payouts$/i })
    expect(clipBtn.classList.contains('dk-btn-main')).toBe(false)
    expect(text(cards[2])).toContain('$12.34 of $50.00 ($37.66 short)')

    // Sync payouts is secondary when claimable rows exist
    const syncBtn = screen.getByRole('button', { name: /Sync payouts/i })
    expect(syncBtn.classList.contains('dk-btn-main')).toBe(false)

    // Exactly one primary button on Payouts screen
    const mainButtons = [...document.querySelectorAll<HTMLButtonElement>('.po-list .dk-btn-main, .po-head .dk-btn-main')]
    expect(mainButtons.length).toBe(1)
    expect(mainButtons[0]).toBe(vyroBtn)
  })
})

// ===========================================================================
// UX503: Signed-in bot profile only, zero withdrawal automation, auto re-read
// ===========================================================================

describe('UX503: Signed-in bot profile only, zero browser fallback, auto re-read on close', () => {
  it('UX503 clicking Claim sends connect_marketplace { marketplace, payouts: true } and re-reads on connection-event', async () => {
    const payouts = [
      makePayoutRow('vyro', {
        ready_to_claim_usd: 19.5,
        can_claim: true
      })
    ]

    const { user, payoutCalls, openerCalls, windowOpenSpy, earningsCalls, emitTauriEvent, setEarnings } =
      await mountPayoutApp({ payouts, startOn: 'Payouts' })

    const beforeEarningsReads = earningsCalls.length
    const claimBtn = screen.getByRole('button', { name: /^Claim$/i })
    await user.click(claimBtn)
    await settle(40)

    expect(payoutCalls).toEqual([{ marketplace: 'vyro', payouts: true, accounts: undefined }])
    expect(openerCalls).toEqual([])
    expect(windowOpenSpy).not.toHaveBeenCalled()

    setEarnings(
      makeEarnings([
        makePayoutRow('vyro', {
          ready_to_claim_usd: 0,
          paid_out_usd: 19.5,
          shortfall_usd: 10,
          requirement: '$0.00 of $10.00 ($10.00 short)',
          can_claim: false
        })
      ])
    )

    await act(async () => {
      emitTauriEvent('connection-event', { marketplace: 'vyro', payouts: true, ok: true })
    })
    await settle(80)

    expect(earningsCalls.length).toBeGreaterThan(beforeEarningsReads)
    expect(text(document.body)).toContain('$19.50')
    expect(screen.queryByRole('button', { name: /^Claim$/i })).toBeNull()
    expect(screen.getByRole('button', { name: /^Open payouts$/i })).toBeTruthy()
  })

  it('UX503 Tauri Rust command contract enforces canonical 5-site allowlist and forbids combining accounts + payouts', () => {
    const mainRs = readFileSync(resolve(process.cwd(), 'src-tauri/src/main.rs'), 'utf8')
    expect(mainRs).toContain('PAYOUT_MARKETPLACES')
    for (const site of PAYOUT_SITE_ORDER) {
      expect(mainRs).toContain(`"${site}"`)
    }
    expect(mainRs).toMatch(/accounts_page\s*&&\s*payouts_page/)
  })
})

// ===========================================================================
// UX504: Home claimable money and Needs you 1-click Claim
// ===========================================================================

describe('UX504: Home claimable money and Needs you 1-click Claim', () => {
  it('UX504 displays exact sum of claimable rows as Ready to claim and offers 1-click Claim in Needs you', async () => {
    const payouts = [
      makePayoutRow('vyro', { ready_to_claim_usd: 14.25, can_claim: true }),
      makePayoutRow('contentrewards', { ready_to_claim_usd: 11.75, can_claim: true }),
      makePayoutRow('clipster', {
        ready_to_claim_usd: 30.0,
        shortfall_usd: 20.0,
        requirement: '$30.00 of $50.00 ($20.00 short)',
        can_claim: false
      })
    ]

    const { user, payoutCalls, openerCalls, windowOpenSpy } = await mountPayoutApp({
      payouts,
      deskOverrides: {
        earnings: { paid_usd: 100, est_usd: 55.0 },
        money: { paid_usd: 100, est_usd: 55.0 }
      },
      startOn: 'Home'
    })

    // Exact sum of claimable rows: 14.25 + 11.75 = $26.00 (excludes Clipster $30 below min and $55 estimate!)
    const bodyText = text(document.body)
    expect(bodyText).toContain('Ready to claim')
    expect(bodyText).toContain('$26.00')

    // Needs you has 1-click Claim buttons at the top for Vyro and Content Rewards (not Clipster)
    const claimBtns = screen.getAllByRole('button', { name: /^Claim$/i })
    expect(claimBtns.length).toBe(2)

    await user.click(claimBtns[0])
    await settle(40)
    expect(payoutCalls).toEqual([{ marketplace: 'vyro', payouts: true, accounts: undefined }])
    expect(openerCalls).toEqual([])
    expect(windowOpenSpy).not.toHaveBeenCalled()
  })

  it('UX504 hides Ready to claim and Needs you Claim items when only estimates or below-min balances exist', async () => {
    const payouts = [
      makePayoutRow('vyro', {
        ready_to_claim_usd: 9.99,
        shortfall_usd: 0.01,
        requirement: '$9.99 of $10.00 ($0.01 short)',
        can_claim: false
      })
    ]

    await mountPayoutApp({
      payouts,
      deskOverrides: {
        earnings: { paid_usd: 0, est_usd: 200.0 },
        money: { paid_usd: 0, est_usd: 200.0 }
      },
      startOn: 'Home'
    })

    expect(screen.queryByRole('button', { name: /^Claim$/i })).toBeNull()
    expect(text(document.body)).not.toContain('Ready to claim')
  })
})

// ===========================================================================
// UX505: Automatic path first, live bot visibility, Topics in Settings, keyboard, 900x580
// ===========================================================================

describe('UX505: Automatic path first, live bot visibility, Topics in Settings, keyboard, and 900x580', () => {
  it('UX505 shows live bot activity in TopBar in 0 clicks across screens and no duplicate buttons on Home', async () => {
    const { user } = await mountPayoutApp({
      payouts: [makePayoutRow('vyro', { ready_to_claim_usd: 15, can_claim: true })],
      deskOverrides: {
        clips: { ready: 2 },
        campaigns: [{ id: 'c1', status: 'joined' }]
      },
      startOn: 'Home'
    })

    const pill = document.querySelector<HTMLElement>('.acc-bot-activity')
    expect(pill).not.toBeNull()
    expect(text(pill!)).toMatch(/next post|clips queued|active campaign/i)

    // Home has no duplicate Open Views / Open Studio buttons
    expect(screen.queryByRole('button', { name: /^Open Views$/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /^Open Studio$/i })).toBeNull()

    // Navigate to Clips -> TopBar live activity stays visible in 0 clicks
    await goTab(user, 'Clips')
    await settle(40)
    const pillAfter = document.querySelector<HTMLElement>('.acc-bot-activity')
    expect(pillAfter).not.toBeNull()
    expect(text(pillAfter!)).toMatch(/next post|clips queued|active campaign/i)
  })

  it('UX505 Onboarding puts Automatic setup first with a single primary Set up by chat button', async () => {
    await mountPayoutApp({
      onboarded: false,
      setup: { has_gemini_key: false, onboarded: false },
      accounts: []
    })

    const bodyText = text(document.body)
    expect(bodyText).toContain('Automatic setup')
    const chatBtns = screen.getAllByRole('button', { name: /Set up by chat/i })
    expect(chatBtns.length).toBe(1)
    expect(chatBtns[0].className).toMatch(/\b(main|dk-btn-main)\b/)
  })

  it('UX505 Settings > Bot and limits exposes Clip topics wired to setup-state and topics-set', async () => {
    const { user, topicsSetCalls } = await mountPayoutApp({
      topicsText: 'finance, tech',
      startOn: 'Settings'
    })

    const botLimitsTab = screen.getByRole('tab', { name: /Bot and limits/i })
    await user.click(botLimitsTab)
    await settle(60)

    const topicsInput = screen.getByLabelText(/Clip topics/i) as HTMLInputElement
    expect(topicsInput.value).toBe('finance, tech')

    await user.clear(topicsInput)
    await user.type(topicsInput, 'sports, comedy')
    const saveBtn = within(topicsInput.closest('section, div')!.parentElement!).getByRole('button', { name: /^Save/i })
    await user.click(saveBtn)
    await settle(60)

    expect(topicsSetCalls).toContain('sports, comedy')
  })

  it('UX505 keyboard navigation works on Payouts Claim button and Setup disclosure, and 900x580 layout rules exist', async () => {
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 900 })
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 580 })
    fireEvent(window, new Event('resize'))

    const payouts = [
      makePayoutRow('vyro', {
        ready_to_claim_usd: 15,
        can_claim: true
      })
    ]
    const { user, payoutCalls } = await mountPayoutApp({ payouts, startOn: 'Payouts' })

    const claimBtn = screen.getByRole('button', { name: /^Claim$/i })
    claimBtn.focus()
    expect(document.activeElement).toBe(claimBtn)
    await user.keyboard('{Enter}')
    await settle(40)
    expect(payoutCalls).toEqual([{ marketplace: 'vyro', payouts: true, accounts: undefined }])

    const summary = screen.getByText(/Setup and payout rules/i)
    const details = summary.closest('details') as HTMLDetailsElement
    expect(details).not.toBeNull()
    expect(details.open).toBe(false)
    await user.click(summary)
    expect(details.open).toBe(true)

    const payoutsCss = readFileSync(resolve(process.cwd(), 'src/components/payouts.css'), 'utf8')
    expect(payoutsCss).toMatch(/@media\s*\(max-width:\s*(960|900|720)px\)/)
  })
})

// ===========================================================================
// UX506: Maximum clicks per task from app open
// ===========================================================================

describe('UX506: Maximum clicks per task from app open', () => {
  it('UX506 reaches Claim money (1 click), Views (1 click), Studio (1 click), and Bot and limits (2 clicks)', async () => {
    const payouts = [makePayoutRow('vyro', { ready_to_claim_usd: 25, can_claim: true })]
    const { user, payoutCalls } = await mountPayoutApp({ payouts, startOn: 'Home' })

    // 1 click from Home: Claim money via Needs you
    await user.click(screen.getByRole('button', { name: /^Claim$/i }))
    await settle(30)
    expect(payoutCalls.length).toBe(1)

    // 1 click from TopBar: Views
    await user.click(tab('Views')!)
    await settle(30)

    // 1 click from TopBar: Studio
    await user.click(tab('Studio')!)
    await settle(30)

    // 2 clicks from anywhere: Settings -> Bot and limits
    await user.click(screen.getByRole('button', { name: /^Settings$/i }))
    await settle(30)
    await user.click(screen.getByRole('tab', { name: /Bot and limits/i }))
    await settle(40)
    expect(screen.getByLabelText(/Clip topics/i)).toBeTruthy()
  })
})

// ===========================================================================
// UX507: Verified payout table, shortfall display, non-pushy setup
// ===========================================================================

describe('UX507: Verified payout table, shortfall display, and non-pushy setup', () => {
  it('UX507 unchecked sites never invent minimums or fees and shortfall is right to the cent', async () => {
    expect(Object.keys(PAYOUT_SITE_SPECS).sort()).toEqual([...PAYOUT_SITE_ORDER].sort())
    expect([...PAYOUT_SITE_ORDER].sort()).toEqual([
      'clipping',
      'clipster',
      'contentrewards',
      'promotefun',
      'tryshoot',
      'vyro'
    ])

    // Promote.fun remains unchecked and must not invent minimums or fees
    const promoteSpec = PAYOUT_SITE_SPECS.promotefun
    expect(promoteSpec.checked_on).toBeNull()
    expect(promoteSpec.min_payout_usd).toBeNull()
    expect(promoteSpec.fee_note).toBeNull()
    expect(promoteSpec.url_confirmed).toBe(false)
    expect(promoteSpec.min_confirmed).toBe(false)
    expect(promoteSpec.button_confirmed).toBe(false)

    // SITE-6: CLIPPING verified payout facts (2026-12-29)
    const clippingSpec = PAYOUT_SITE_SPECS.clipping
    expect(clippingSpec.checked_on).toBe('2026-12-29')
    expect(clippingSpec.min_payout_usd).toBe(0)
    expect(clippingSpec.min_confirmed).toBe(true)
    expect(clippingSpec.bot_browser_allowed).toBe(false)
    expect(clippingSpec.url_confirmed).toBe(false)
    expect(clippingSpec.button_confirmed).toBe(false)
    expect(clippingSpec.sync_supported).toBe(false)
    expect((clippingSpec.sync_reason ?? '').trim().length).toBeGreaterThan(0)

    // SITE-6: Try Shoot verified payout facts (2026-12-29)
    const tryshootSpec = PAYOUT_SITE_SPECS.tryshoot
    expect(tryshootSpec.checked_on).toBe('2026-12-29')
    expect(tryshootSpec.min_payout_usd).toBe(10)
    expect(tryshootSpec.min_confirmed).toBe(true)
    expect(tryshootSpec.bot_browser_allowed).toBe(true)
    expect(tryshootSpec.url_confirmed).toBe(false)
    expect(tryshootSpec.button_confirmed).toBe(false)
    expect(tryshootSpec.sync_supported).toBe(false)
    expect((tryshootSpec.sync_reason ?? '').trim().length).toBeGreaterThan(0)
    expect(tryshootSpec.fee_note).toMatch(/7%/)

    expect(fmtShortfall(1.17, 10)).toBe('$1.17 of $10.00 ($8.83 short)')
    expect(fmtShortfall(9.99, 10)).toBe('$9.99 of $10.00 ($0.01 short)')
    expect(fmtShortfall(49.99, 50)).toBe('$49.99 of $50.00 ($0.01 short)')

    const payouts = [
      makePayoutRow('vyro', {
        ready_to_claim_usd: 1.17,
        shortfall_usd: 8.83,
        requirement: '$1.17 of $10.00 ($8.83 short)',
        can_claim: false
      })
    ]
    await mountPayoutApp({ payouts, startOn: 'Payouts' })

    const card = document.querySelector<HTMLElement>('.po-card')!
    expect(text(card)).toContain('$1.17 of $10.00 ($8.83 short)')
    expect(within(card).queryByRole('button', { name: /^Claim$/i })).toBeNull()
    expect(within(card).getByRole('button', { name: /^Open payouts$/i })).toBeTruthy()
    const details = within(card).getByText(/Setup and payout rules/i).closest('details') as HTMLDetailsElement
    expect(details.open).toBe(false)
  })
})

// ===========================================================================
// UX508: Accounts fewest-clicks polish
// ===========================================================================

describe('UX508: Accounts switch dialog, single other-computer control, full-width single clip strip', () => {
  it('UX508 switch dialog has ONE dismiss action (Close, no duplicate Cancel) and .acc-connect-acts', async () => {
    const { user } = await mountPayoutApp({
      accounts: [
        { id: 'yt_1', platform: 'youtube', handle: 'alpha_channel', state: 'connected', active: true, posting: true }
      ],
      startOn: 'Home'
    })

    const moreBtn = screen.getByRole('button', { name: /more|actions|menu/i })
    await user.click(moreBtn)
    await settle(30)
    await user.click(screen.getByRole('menuitem', { name: /Use another account/i }))
    await settle(40)

    const dlg = dialog()!
    expect(dlg).not.toBeNull()
    expect(within(dlg).getByRole('button', { name: /^Close$/i })).toBeTruthy()
    expect(within(dlg).queryByRole('button', { name: /^Cancel$/i })).toBeNull()
    expect(dlg.querySelector('.acc-connect-acts')).not.toBeNull()
  })

  it('UX508 shows Other computer in exactly one place: header button when unconfigured OR .acc-oc-bar when configured', async () => {
    // Case A: Not configured -> header button present, .acc-oc-bar absent
    await mountPayoutApp({
      otherComputer: {
        ok: true,
        configured: false,
        source: null,
        computer: null,
        status_time: null,
        fetched_at: null,
        age_minutes: null,
        stale: false,
        offline: false,
        refreshed: false,
        refresh_error: null,
        accounts: [],
        posts: []
      },
      startOn: 'Home'
    })
    expect(document.querySelector('.acc-oc-bar')).toBeNull()
    expect(screen.getAllByRole('button', { name: /Other computer/i }).length).toBe(1)

    cleanup()

    // Case B: Configured -> single .acc-oc-bar with Refresh and Source, NO duplicate header Other computer button
    await mountPayoutApp({
      otherComputer: {
        ok: true,
        configured: true,
        source: { kind: 'git', name: 'Office PC', url: 'https://example.invalid/ops.git' },
        computer: 'Office PC',
        status_time: atMinutesAgo(2),
        fetched_at: atMinutesAgo(2),
        age_minutes: 2,
        stale: false,
        offline: false,
        refreshed: false,
        refresh_error: null,
        accounts: [],
        posts: []
      },
      startOn: 'Home'
    })
    const bars = document.querySelectorAll('.acc-oc-bar')
    expect(bars.length).toBe(1)
    expect(within(bars[0] as HTMLElement).getByRole('button', { name: /Refresh/i })).toBeTruthy()
    expect(within(bars[0] as HTMLElement).getByRole('button', { name: /Source/i })).toBeTruthy()
    expect(screen.queryByRole('button', { name: /^Other computer$/i })).toBeNull()
  })

  it('UX508 single post strip gets .acc-posts-single and accounts.css uses auto-fit', async () => {
    const accountsCss = readFileSync(resolve(process.cwd(), 'src/accounts/accounts.css'), 'utf8')
    expect(accountsCss).toMatch(/\.acc-posts\s*\{[^}]*auto-fit/)
    expect(accountsCss).toMatch(/\.acc-posts\.acc-posts-single/)

    await mountPayoutApp({
      accounts: [
        { id: 'yt_1', platform: 'youtube', handle: 'alpha_channel', state: 'connected', active: true, posting: true }
      ],
      deskOverrides: {
        posts: [
          {
            id: 101,
            account_id: 'yt_1',
            platform: 'youtube',
            status: 'posted',
            views: 4200,
            campaign_title: 'Test Camp',
            posted_at: atMinutesAgo(30)
          }
        ]
      },
      startOn: 'Home'
    })

    const strip = document.querySelector('.acc-posts')
    expect(strip).not.toBeNull()
    expect(strip!.classList.contains('acc-posts-single')).toBe(true)
  })
})
