// @vitest-environment jsdom
// Independent specification-derived tests for CLIPPING and Try Shoot integration (SITE-1 to SITE-8).
// Authored solely from app-rules.md and public TypeScript contracts.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as fc from 'fast-check'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ConnectSetup } from '../src/accounts/ConnectSetup'
import { refreshBotApp } from '../src/accounts/useBotApp'
import { validateToolCall } from '../src/chat/tools'
import type { LiveSetupState } from '../src/chat/types'
import ReadyForYou, { useReviewList } from '../src/components/ReadyForYou'
import { isPastedSource, pastedSource } from '../src/desk/pastedCampaign'
import {
  PAYOUT_SITE_ORDER,
  PAYOUT_SITE_SPECS,
  buildVisiblePayouts,
  canonicalPayoutSite,
  fmtPayoutFactsLine,
  type PayoutSite
} from '../src/desk/payouts'
import type {
  BotMarketplaceSetting,
  ConnectionState,
  MarketplaceConnection,
  MarketplaceEarningsResult,
  PayoutRow,
  ReviewClip
} from '../src/types'
import { atMinutesAgo, goTab, installUxBBridge, makeBaseDesk, open, settle, text, withAccounts } from './ux-b-kit'
import { installJsdomPolyfills } from './wire/ui-kit'

installJsdomPolyfills()

const SEED = 20261229

const CANONICAL_M = ['clipster', 'vyro', 'clipping', 'tryshoot', 'promotefun', 'contentrewards'] as const
const CAMPAIGN_C = ['clipster', 'vyro', 'clipping', 'tryshoot', 'contentrewards'] as const
const NON_FORBIDDEN_C = ['clipster', 'vyro', 'tryshoot', 'contentrewards'] as const
const FORBIDDEN_F = new Set<string>(['clipping'])
const HAND_ENTERED_H = ['clipping', 'tryshoot', 'promotefun'] as const

const ALIAS_MAP: ReadonlyArray<[string, PayoutSite]> = [
  ['clipster', 'clipster'],
  ['vyro', 'vyro'],
  ['clipping', 'clipping'],
  ['clipping.net', 'clipping'],
  ['tryshoot', 'tryshoot'],
  ['shoot', 'tryshoot'],
  ['tryshoot.com', 'tryshoot'],
  ['promotefun', 'promotefun'],
  ['promote', 'promotefun'],
  ['promote.fun', 'promotefun'],
  ['contentrewards', 'contentrewards'],
  ['cr', 'contentrewards']
]

const KNOWN_ALIAS_SET = new Set(ALIAS_MAP.map(([k]) => k.toLowerCase()))

function randomCase(s: string, mask: number): string {
  let out = ''
  for (let i = 0; i < s.length; i += 1) {
    const ch = s[i]
    out += ((mask >>> (i % 31)) & 1) === 1 ? ch.toUpperCase() : ch.toLowerCase()
  }
  return out
}

function makeLiveState(overrides: Partial<LiveSetupState> = {}): LiveSetupState {
  return {
    engine: 'publik',
    publik: {
      signed_in: true,
      handle: 'tester',
      choice: 'publik',
      provider: 'publik',
      balance_micros: 500_000,
      plan: { kind: 'pack', label: 'Starter' }
    } as LiveSetupState['publik'],
    hasGeminiKey: false,
    ollamaRunning: false,
    browserReady: true,
    botRunning: false,
    botInstalled: true,
    accounts: [],
    businessSources: [],
    marketplaces: [],
    connectedPlatforms: {},
    topics: { preferred: [], lanes: [], by_account: {} },
    limits: {},
    appeals: { mode: 'review', about: '', pendingCount: 0 },
    profit: { profile: 'steady', enabled: true },
    campaigns: [],
    nextStage: 'accounts',
    botError: null,
    ...overrides
  }
}

function makePayoutRow(marketplace: PayoutSite, overrides: Partial<PayoutRow> = {}): PayoutRow {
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
    sync_supported: spec.sync_supported,
    sync_reason: spec.sync_reason,
    bot_browser_allowed: spec.bot_browser_allowed,
    has_signin: true,
    connection_status: marketplace === 'clipping' ? 'self_reported' : 'connected',
    new_clips_enabled: true,
    read: spec.sync_supported,
    last_synced_at: spec.sync_supported ? atMinutesAgo(5) : null,
    ready_to_claim_usd: spec.sync_supported ? 0 : null,
    shortfall_usd: null,
    waiting_usd: spec.sync_supported ? 0 : null,
    waiting_reason: null,
    waiting_until: null,
    paid_out_usd: spec.sync_supported ? 0 : null,
    min_payout_usd: spec.min_payout_usd,
    requirement: null,
    can_claim: false,
    visible: true,
    ...overrides
  }
}

async function openLoginsPanel(user: ReturnType<typeof userEvent.setup>): Promise<HTMLElement> {
  const existing = document.querySelector<HTMLElement>('[data-testid="platforms-panel"]')
  if (existing) return existing
  const toggleBtn = screen.getByRole('button', { name: /Logins|Platforms/i })
  await user.click(toggleBtn)
  await settle(60)
  const panel = document.querySelector<HTMLElement>('[data-testid="platforms-panel"]')
  if (panel) return panel
  return screen.getByRole('main')
}

function findSiteContainer(root: HTMLElement, labelRegex: RegExp): HTMLElement {
  const matches = within(root).getAllByText(labelRegex)
  for (const node of matches) {
    const card =
      node.closest<HTMLElement>('[data-marketplace]') ??
      node.closest<HTMLElement>('article') ??
      node.closest<HTMLElement>('li') ??
      node.closest<HTMLElement>('.mkt-card') ??
      node.closest<HTMLElement>('.platform-row') ??
      node.closest<HTMLElement>('tr') ??
      node.parentElement
    if (card && card !== root) return card
  }
  throw new Error(`Could not find site container matching ${labelRegex}`)
}

async function openAppWithSites(opts: {
  tab: 'Campaigns' | 'Payouts'
  connections?: MarketplaceConnection[]
  marketplaces?: BotMarketplaceSetting[] | null
  payoutRows?: PayoutRow[]
  earnings?: Partial<MarketplaceEarningsResult>
  botHooks?: Record<string, (flags: Record<string, string>) => unknown>
}) {
  const connectCalls: Array<{ marketplace: string; payouts?: boolean; accounts?: boolean }> = []
  const openedUrls: string[] = []
  const selfConfirmCalls: Array<Record<string, string>> = []
  const campaignAddCalls: Array<string[]> = []

  const connections: MarketplaceConnection[] = (
    opts.connections ?? [
      { marketplace: 'clipster', status: 'not_connected', last_checked_at: null },
      { marketplace: 'vyro', status: 'not_connected', last_checked_at: null },
      { marketplace: 'clipping', status: 'not_connected', last_checked_at: null },
      { marketplace: 'tryshoot', status: 'not_connected', last_checked_at: null },
      { marketplace: 'contentrewards', status: 'not_connected', last_checked_at: null }
    ]
  ).map((c) => ({ ...c }))

  const payoutRows = opts.payoutRows ?? []

  const earningsPayload: MarketplaceEarningsResult = {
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
    payouts: payoutRows,
    ...opts.earnings
  }

  let bridgeHandle!: ReturnType<typeof installUxBBridge>

  const run = await open(
    {
      bot: { installed: true, running: true, pid: 4242, posting_on: true },
      setup: { has_gemini_key: true, onboarded: true }
    },
    (fake) => {
      withAccounts([
        { id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }
      ])(fake)
      fake.state.desk = makeBaseDesk({
        payouts: payoutRows.length > 0 ? { sites: payoutRows } : undefined
      })
      bridgeHandle = installUxBBridge(fake, {
        connections,
        marketplaceEarnings: earningsPayload as unknown as Record<string, unknown>
      })

      if (opts.marketplaces !== null) {
        const store = (opts.marketplaces ?? []).map((m) => ({ ...m }))
        fake.answers['marketplaces-get'] = () => ({
          ok: true,
          marketplaces: store.map((m) => ({ ...m }))
        })
        fake.answers['marketplace-set'] = (fl: Record<string, string>) => {
          const idx = store.findIndex((m) => m.name === fl.name)
          const next = fl['new-clips'] === 'true'
          if (idx >= 0) store[idx].new_clips = next
          else store.push({ name: fl.name, new_clips: next })
          return { ok: true, marketplaces: store.map((m) => ({ ...m })) }
        }
      } else {
        fake.answers['marketplaces-get'] = () => ({ ok: false, error: 'unavailable' })
      }

      fake.answers['connect_marketplace'] = (args: {
        marketplace: string
        payouts?: boolean
        accounts?: boolean
      }) => {
        connectCalls.push({
          marketplace: args?.marketplace,
          payouts: args?.payouts,
          accounts: args?.accounts
        })
        return null
      }

      fake.answers['plugin:opener|open_url'] = (args: { url?: string }) => {
        openedUrls.push(String(args?.url ?? ''))
        return null
      }

      fake.answers['connection-self-confirm'] = (fl: Record<string, string>) => {
        selfConfirmCalls.push({ ...fl })
        const name = canonicalPayoutSite(fl.name ?? '') ?? fl.name
        const confirmed = fl.confirmed === 'true' || fl.confirmed === '1'
        const nextStatus: ConnectionState = confirmed ? 'self_reported' : 'not_connected'
        const existing = connections.find((c) => canonicalPayoutSite(c.marketplace) === name)
        if (existing) existing.status = nextStatus
        else connections.push({ marketplace: name, status: nextStatus, last_checked_at: null })
        bridgeHandle.setConnections(connections.map((c) => ({ ...c })))
        return { ok: true, marketplace: name, status: nextStatus }
      }

      fake.answers['campaign-add'] = (fl: Record<string, string>) => {
        const last = fake.calls.filter((c: { verb: string }) => c.verb === 'campaign-add').at(-1)
        campaignAddCalls.push(last ? [...last.args] : [])
        if (opts.botHooks?.['campaign-add']) return opts.botHooks['campaign-add'](fl)
        return {
          ok: true,
          id: `${fl.source}:added-1`,
          key: `${fl.source}:added-1`,
          source: fl.source,
          title: fl.title || 'Added Campaign',
          url: fl.url,
          status: 'joined'
        }
      }

      for (const [verb, fn] of Object.entries(opts.botHooks ?? {})) {
        if (verb === 'campaign-add') continue
        fake.answers[verb] = fn
      }
    }
  )

  await settle(60)
  if (opts.tab === 'Campaigns') {
    await goTab(run.user, 'Campaigns')
    await settle(60)
  } else {
    await goTab(run.user, 'Clips')
    await settle(40)
    await run.user.click(screen.getByRole('button', { name: /^Payouts/i }))
    await settle(60)
  }

  return {
    ...run,
    connectCalls,
    openedUrls,
    selfConfirmCalls,
    campaignAddCalls
  }
}

function installConnectSetupTauriMock() {
  const invokeCalls: Array<{ cmd: string; payload: Record<string, unknown> }> = []
  const w = window as unknown as Record<string, unknown>
  w.isTauri = true
  w.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: () => {} }
  w.__TAURI_INTERNALS__ = {
    metadata: { currentWindow: { label: 'main' }, currentWebview: { label: 'main', windowLabel: 'main' } },
    transformCallback: () => 1,
    unregisterCallback: () => {},
    convertFileSrc: (p: string) => p,
    invoke: async (cmd: string, payload?: Record<string, unknown>) => {
      if (String(cmd).startsWith('plugin:event')) return 1
      const p = payload ?? {}
      invokeCalls.push({ cmd, payload: p })
      if (cmd === 'bot_app') {
        if (p.verb === 'connect-run-status') return { ok: true, run: null, attempts: [] }
        if (p.verb === 'status') return { ok: true, accounts: [], bot: { running: false }, llm: 'publik' }
        if (p.verb === 'other-computer-status') return { ok: true, configured: false }
      }
      return { ok: true }
    }
  }
  return invokeCalls
}

function installReadyBridge(clips: ReviewClip[]) {
  const calls: Array<{ cmd: string; verb?: string; args: string[] }> = []
  const openedUrls: string[] = []
  const copiedTexts: string[] = []
  let list = clips.map((c) => ({ ...c }))

  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: {
      writeText: async (s: string) => {
        copiedTexts.push(s)
      }
    }
  })

  const w = window as unknown as Record<string, unknown>
  w.isTauri = true
  w.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: () => {} }
  w.__TAURI_INTERNALS__ = {
    metadata: { currentWindow: { label: 'main' }, currentWebview: { label: 'main', windowLabel: 'main' } },
    transformCallback: () => 1,
    unregisterCallback: () => {},
    convertFileSrc: (p: string) => `asset://${p}`,
    invoke: async (cmd: string, payload?: Record<string, unknown>) => {
      if (String(cmd).startsWith('plugin:event')) return 1
      const p = payload ?? {}
      const verb = typeof p.verb === 'string' ? p.verb : undefined
      const args = Array.isArray(p.args) ? p.args.map(String) : []
      calls.push({ cmd, verb, args })
      if (cmd === 'plugin:opener|open_url') {
        openedUrls.push(String(p.url ?? ''))
        return null
      }
      if (cmd === 'bot_app' && verb === 'review-list') {
        return { ok: true, clips: list.map((c) => ({ ...c })), waiting: list.filter((c) => c.state === 'waiting').length }
      }
      if (cmd === 'bot_app' && verb === 'campaign-handed-in') {
        const idIdx = args.indexOf('--id')
        const id = idIdx >= 0 ? args[idIdx + 1] : ''
        list = list.map((c) => (c.id === id ? { ...c, handed_in: true } : c))
        return { ok: true, id, handed_in: true }
      }
      if (cmd === 'desk_read') {
        return { ok: true, source: 'local', status: makeBaseDesk() }
      }
      return { ok: true }
    }
  }

  return { calls, openedUrls, copiedTexts }
}

function ReadyHost() {
  const { data, error, refresh } = useReviewList()
  return <ReadyForYou data={data} error={error} refresh={refresh} onBack={() => {}} />
}

function makeHandInClip(overrides: Partial<ReviewClip> = {}): ReviewClip {
  return {
    id: 'clip-handin-1',
    state: 'posted',
    revision: 'rev-1',
    note: '',
    wait_until: null,
    video: null,
    caption: 'Check out this clip.',
    title: 'Posted Highlight',
    account: '@creator1',
    platform: 'youtube',
    campaign: 'Try Shoot Launch Campaign',
    marketplace: 'tryshoot',
    cpm: 2.5,
    min_views: 1000,
    max_payout: 250,
    expires_at: new Date(Date.now() + 86_400_000).toISOString(),
    manual: false,
    hand_in_required: true,
    handed_in: false,
    hand_in_window_minutes: 30,
    hand_in_deadline_at: new Date(Date.now() + 30 * 60_000).toISOString(),
    hand_in_seconds_left: 1800,
    hand_in_expired: false,
    campaign_url: 'https://tryshoot.com/campaigns/launch-1',
    post_url: 'https://youtube.com/shorts/TS_HANDIN_1',
    posted_at: new Date().toISOString(),
    ...overrides
  }
}

afterEach(() => {
  vi.useRealTimers()
  cleanup()
  vi.restoreAllMocks()
})

// ===========================================================================
// SITE-1: Single canonical ID and alias normalization across UI and Tauri
// ===========================================================================

describe('SITE-1: Canonical IDs and alias normalization', () => {
  it('PAYOUT_SITE_ORDER contains exactly the 6 canonical IDs in M with no legacy aliases', () => {
    expect([...PAYOUT_SITE_ORDER].sort()).toEqual([...CANONICAL_M].sort())
    expect(new Set(PAYOUT_SITE_ORDER).size).toBe(CANONICAL_M.length)
    for (const legacy of ['shoot', 'promote', 'cr', 'clipping.net', 'tryshoot.com', 'promote.fun']) {
      expect((PAYOUT_SITE_ORDER as readonly string[]).includes(legacy)).toBe(false)
    }
  })

  it('isPastedSource accepts only canonical IDs in H and rejects legacy aliases, mixed case, and non-H sites', () => {
    for (const id of HAND_ENTERED_H) {
      expect(isPastedSource(id)).toBe(true)
    }
    const rejected = [
      'clipster',
      'vyro',
      'contentrewards',
      'shoot',
      'promote',
      'clipping.net',
      'tryshoot.com',
      'promote.fun',
      'CLIPPING',
      'TryShoot',
      'PromoteFun',
      'clipping ',
      ''
    ]
    for (const bad of rejected) {
      expect(isPastedSource(bad)).toBe(false)
    }
  })

  it('canonicalPayoutSite normalizes every legacy alias across mixed case and whitespace and rejects near-miss look-alikes (seeded fast-check)', () => {
    fc.assert(
      fc.property(
        fc.constantFrom(...ALIAS_MAP),
        fc.integer({ min: 0, max: 0x7fffffff }),
        fc.constantFrom('', ' ', '  ', '\t'),
        fc.constantFrom('', ' ', '  '),
        ([alias, expected], mask, pre, post) => {
          const mixed = `${pre}${randomCase(alias, mask)}${post}`
          expect(canonicalPayoutSite(mixed)).toBe(expected)
        }
      ),
      { seed: SEED, numRuns: 300 }
    )

    const nearMisses = [
      '',
      '   ',
      'shoot.com',
      'tryshoot.net',
      'tryshoot.com.evil.com',
      'evil-tryshoot.com',
      'clipping.com',
      'clipping.org',
      'myclipping.net',
      'clipping.net.evil.com',
      'promote.com',
      'promotefun.com',
      'promote.fun.evil.com',
      'clipster.gg',
      'vyro.app',
      'cr2',
      'content-rewards-fake'
    ]
    for (const bad of nearMisses) {
      expect(canonicalPayoutSite(bad)).toBeNull()
    }

    fc.assert(
      fc.property(
        fc.constantFrom(...ALIAS_MAP.map(([a]) => a)),
        fc.constantFrom('.evil.com', '-fake', '2', '.org', 'x'),
        (base, suffix) => {
          const mutated = `${base}${suffix}`
          if (!KNOWN_ALIAS_SET.has(mutated.toLowerCase())) {
            expect(canonicalPayoutSite(mutated)).toBeNull()
          }
        }
      ),
      { seed: SEED, numRuns: 200 }
    )
  })

  it('canonicalPayoutSite rejects arbitrary strings outside dom(A) including Object.prototype property names (seeded fast-check)', () => {
    for (const protoKey of ['__proto__', 'constructor', 'toString', 'valueOf', 'hasOwnProperty']) {
      expect(canonicalPayoutSite(protoKey)).toBeNull()
    }

    fc.assert(
      fc.property(fc.string({ maxLength: 32 }), (raw) => {
        const res = canonicalPayoutSite(raw)
        if (res !== null) {
          expect((CANONICAL_M as readonly string[]).includes(res)).toBe(true)
          expect(canonicalPayoutSite(res)).toBe(res)
        }
      }),
      { seed: SEED, numRuns: 300 }
    )
  })

  it('buildVisiblePayouts normalizes legacy alias connection rows into single canonical M entries and drops unknown sites', () => {
    const connections: MarketplaceConnection[] = [
      { marketplace: 'shoot', status: 'connected', last_checked_at: atMinutesAgo(3) },
      { marketplace: 'clipping.net', status: 'self_reported', last_checked_at: null },
      { marketplace: 'promote', status: 'connected', last_checked_at: null },
      { marketplace: 'cr', status: 'connected', last_checked_at: atMinutesAgo(3) },
      { marketplace: 'evil-clipping.net', status: 'connected', last_checked_at: null }
    ]
    const rows = buildVisiblePayouts(null, connections, null)
    const ids = rows.map((r) => r.marketplace)
    expect(ids).toContain('tryshoot')
    expect(ids).toContain('clipping')
    expect(ids).toContain('promotefun')
    expect(ids).toContain('contentrewards')
    expect(ids).not.toContain('shoot')
    expect(ids).not.toContain('clipping.net')
    expect(ids).not.toContain('promote')
    expect(ids).not.toContain('cr')
    expect(ids).not.toContain('evil-clipping.net')
    expect(new Set(ids).size).toBe(ids.length)
  })

  it('Campaigns Logins default surface shows all 5 marketplaces in C and excludes promotefun', async () => {
    const { user } = await openAppWithSites({
      tab: 'Campaigns',
      marketplaces: null
    })
    const panel = await openLoginsPanel(user)
    const panelText = panel.textContent ?? ''
    expect(panelText).toMatch(/Clipster/i)
    expect(panelText).toMatch(/Vyro/i)
    expect(panelText).toMatch(/CLIPPING/)
    expect(panelText).toMatch(/Try Shoot/i)
    expect(panelText).toMatch(/Content Rewards/i)
    expect(panelText).not.toMatch(/Promote\.fun/i)
  })

  it('chat validateToolCall accepts canonical marketplaces including tryshoot, normalizes legacy alias shoot -> tryshoot, and rejects look-alikes', () => {
    const state = makeLiveState()

    const clipster = validateToolCall(
      { name: 'connect_platform', args: { marketplace: 'clipster' } },
      state
    )
    expect(clipster.ok, JSON.stringify(clipster)).toBe(true)

    const canonical = validateToolCall(
      { name: 'connect_platform', args: { marketplace: 'tryshoot' } },
      state
    )
    expect(canonical.ok, JSON.stringify(canonical)).toBe(true)
    if (canonical.ok) {
      expect(canonical.call.args.marketplace).toBe('tryshoot')
    }

    const legacyAlias = validateToolCall(
      { name: 'connect_platform', args: { marketplace: 'shoot' } },
      state
    )
    expect(legacyAlias.ok, JSON.stringify(legacyAlias)).toBe(true)
    if (legacyAlias.ok) {
      expect(legacyAlias.call.args.marketplace).toBe('tryshoot')
    }

    const unknown = validateToolCall(
      { name: 'connect_platform', args: { marketplace: 'tryshoot.com.evil.com' } },
      state
    )
    expect(unknown.ok).toBe(false)
  })
})

// ===========================================================================
// SITE-2: Browser-only marketplace sign-in (zero passwords in app or Tauri)
// ===========================================================================

describe('SITE-2: Browser-only marketplace sign-in with zero password inputs', () => {
  it('ConnectSetup marketplace cards render zero Username/Password inputs', async () => {
    installConnectSetupTauriMock()
    await refreshBotApp()
    const user = userEvent.setup()

    render(<ConnectSetup />)
    await user.click(screen.getByRole('button', { name: /Marketplace sign-in/i }))

    const tryShootCard = await screen.findByRole('article', { name: /Try Shoot/i })
    expect(within(tryShootCard).queryByLabelText(/Password/i)).toBeNull()
    expect(within(tryShootCard).queryByLabelText(/Username or email/i)).toBeNull()

    for (const marketLabel of [/Clipster/i, /Vyro/i, /Try Shoot/i, /Promote\.fun/i, /Content Rewards/i]) {
      const card = screen.queryByRole('article', { name: marketLabel })
      if (!card) continue
      expect(within(card).queryByLabelText(/Password/i)).toBeNull()
      expect(within(card).queryByLabelText(/Username or email/i)).toBeNull()
    }
  })

  it('ConnectSetup browser sign-in for Try Shoot dispatches connect_local with canonical target tryshoot, manual: true, and null login/password', async () => {
    const invokeCalls = installConnectSetupTauriMock()
    await refreshBotApp()
    const user = userEvent.setup()

    render(<ConnectSetup />)
    await user.click(screen.getByRole('button', { name: /Marketplace sign-in/i }))

    const tryShootCard = await screen.findByRole('article', { name: /Try Shoot/i })
    const browserBtn =
      within(tryShootCard).queryByRole('button', { name: /Open the tab|Open browser|Sign in yourself|Browser/i }) ??
      within(tryShootCard).getByRole('button', { name: /Sign in|Connect|Open/i })
    await user.click(browserBtn)

    await waitFor(() => {
      const localCalls = invokeCalls.filter((c) => c.cmd === 'connect_local')
      expect(localCalls.length).toBeGreaterThanOrEqual(1)
      const req = (localCalls[0].payload.request ?? localCalls[0].payload) as Record<string, unknown>
      expect(req.target).toBe('tryshoot')
      expect(req.manual).toBe(true)
      expect(req.login ?? null).toBeNull()
      expect(req.password ?? null).toBeNull()
    })
  })
})

// ===========================================================================
// SITE-3: Truthful connection status
// ===========================================================================

describe('SITE-3: Truthful connection status on Campaigns Logins', () => {
  it('renders Not checked for Try Shoot unverified, Signed in for Try Shoot connected, and You said this is connected for CLIPPING self_reported', async () => {
    const { user } = await openAppWithSites({
      tab: 'Campaigns',
      marketplaces: [
        { name: 'clipster', new_clips: true },
        { name: 'vyro', new_clips: true },
        { name: 'clipping', new_clips: true },
        { name: 'tryshoot', new_clips: true },
        { name: 'contentrewards', new_clips: true }
      ],
      connections: [
        { marketplace: 'clipster', status: 'connected', last_checked_at: atMinutesAgo(2) },
        { marketplace: 'vyro', status: 'unverified', last_checked_at: null },
        { marketplace: 'clipping', status: 'self_reported', last_checked_at: null },
        { marketplace: 'tryshoot', status: 'unverified', last_checked_at: null },
        { marketplace: 'contentrewards', status: 'not_connected', last_checked_at: null }
      ]
    })

    const panel = await openLoginsPanel(user)

    const tryShootCard = findSiteContainer(panel, /^Try Shoot$/i)
    expect(tryShootCard.textContent).toContain('Not checked')
    expect(tryShootCard.textContent).not.toContain('Signed in')

    const clippingCard = findSiteContainer(panel, /^CLIPPING$/)
    expect(clippingCard.textContent).toContain('You said this is connected')
    expect(clippingCard.textContent).not.toContain('Signed in')

    const clipsterCard = findSiteContainer(panel, /^Clipster$/i)
    expect(clipsterCard.textContent).toContain('Signed in')
  })

  it('never renders Signed in for CLIPPING (m in F) even if a stale/forged backend row claims status = connected', async () => {
    const { user } = await openAppWithSites({
      tab: 'Campaigns',
      marketplaces: [
        { name: 'clipping', new_clips: true },
        { name: 'tryshoot', new_clips: true }
      ],
      connections: [
        { marketplace: 'clipping', status: 'connected', last_checked_at: atMinutesAgo(1) },
        { marketplace: 'tryshoot', status: 'connected', last_checked_at: atMinutesAgo(1) }
      ]
    })

    const panel = await openLoginsPanel(user)
    const clippingCard = findSiteContainer(panel, /^CLIPPING$/)
    expect(clippingCard.textContent).not.toContain('Signed in')

    const tryShootCard = findSiteContainer(panel, /^Try Shoot$/i)
    expect(tryShootCard.textContent).toContain('Signed in')
  })

  it('biconditional status property across non-forbidden C x ConnectionState (seeded fast-check)', async () => {
    const labels: Record<(typeof NON_FORBIDDEN_C)[number], RegExp> = {
      clipster: /^Clipster$/i,
      vyro: /^Vyro$/i,
      tryshoot: /^Try Shoot$/i,
      contentrewards: /^Content Rewards$/i
    }
    const states: readonly ConnectionState[] = [
      'not_connected',
      'needs_login',
      'connected',
      'unverified',
      'self_reported',
      'busy'
    ]

    await fc.assert(
      fc.asyncProperty(
        fc.constantFrom(...NON_FORBIDDEN_C),
        fc.constantFrom(...states),
        async (market, status) => {
          cleanup()
          const { user } = await openAppWithSites({
            tab: 'Campaigns',
            marketplaces: CAMPAIGN_C.map((name) => ({ name, new_clips: true })),
            connections: CAMPAIGN_C.map((m) => ({
              marketplace: m,
              status: m === market ? status : 'not_connected',
              last_checked_at: null
            }))
          })
          const panel = await openLoginsPanel(user)
          const card = findSiteContainer(panel, labels[market])
          const cardText = card.textContent ?? ''
          const shouldBeSignedIn = !FORBIDDEN_F.has(market) && status === 'connected'

          if (shouldBeSignedIn) {
            expect(cardText).toContain('Signed in')
          } else {
            expect(cardText).not.toContain('Signed in')
          }
          if (status === 'unverified') {
            expect(cardText).toContain('Not checked')
          }
          if (status === 'self_reported') {
            expect(cardText).toContain('You said this is connected')
          }
          cleanup()
        }
      ),
      { seed: SEED, numRuns: 16 }
    )
  }, 60_000)
})

// ===========================================================================
// SITE-4: Automated sync disabled with visible reason for CLIPPING and Try Shoot
// ===========================================================================

describe('SITE-4: Automated sync disabled with verbatim sync_reason', () => {
  it('PAYOUT_SITE_SPECS marks every m in H with sync_supported = false and non-empty policy-citing sync_reason', () => {
    for (const m of HAND_ENTERED_H) {
      const spec = PAYOUT_SITE_SPECS[m]
      expect(spec.sync_supported).toBe(false)
      expect(typeof spec.sync_reason).toBe('string')
      expect((spec.sync_reason ?? '').trim().length).toBeGreaterThan(0)
    }
    expect(PAYOUT_SITE_SPECS.clipping.sync_reason).toMatch(/section\s*4/i)
    expect(PAYOUT_SITE_SPECS.clipping.sync_reason).toMatch(/automated/i)
    expect(PAYOUT_SITE_SPECS.tryshoot.sync_reason).toMatch(/scrap/i)
    expect(PAYOUT_SITE_SPECS.tryshoot.sync_reason).toMatch(/rate limit/i)
    expect(PAYOUT_SITE_SPECS.tryshoot.sync_reason).toMatch(/submission limit/i)
  })

  it('Campaigns Logins displays sync_reason verbatim for CLIPPING and Try Shoot', async () => {
    const customClippingReason = PAYOUT_SITE_SPECS.clipping.sync_reason!
    const customTryShootReason = PAYOUT_SITE_SPECS.tryshoot.sync_reason!
    const { user } = await openAppWithSites({
      tab: 'Campaigns',
      marketplaces: [
        { name: 'clipster', new_clips: true, sync_supported: true, sync_reason: null },
        {
          name: 'clipping',
          new_clips: true,
          sync_supported: false,
          sync_reason: customClippingReason,
          bot_browser_allowed: false
        },
        {
          name: 'tryshoot',
          new_clips: true,
          sync_supported: false,
          sync_reason: customTryShootReason,
          bot_browser_allowed: true
        }
      ],
      connections: [
        { marketplace: 'clipping', status: 'self_reported', last_checked_at: null },
        { marketplace: 'tryshoot', status: 'unverified', last_checked_at: null }
      ]
    })

    const panel = await openLoginsPanel(user)
    expect(panel.textContent).toContain(customClippingReason)
    expect(panel.textContent).toContain(customTryShootReason)
  })

  it('Clips > Payouts displays sync_reason verbatim whenever sync_supported is false and read is false', async () => {
    const clippingRow = makePayoutRow('clipping', {
      read: false,
      sync_supported: false,
      sync_reason: PAYOUT_SITE_SPECS.clipping.sync_reason!
    })
    const tryShootRow = makePayoutRow('tryshoot', {
      read: false,
      sync_supported: false,
      sync_reason: PAYOUT_SITE_SPECS.tryshoot.sync_reason!
    })
    const customReason = 'Custom bot-supplied sync ban notice 2026-12-29.'
    const promoteRow = makePayoutRow('promotefun', {
      read: false,
      sync_supported: false,
      sync_reason: customReason
    })

    await openAppWithSites({
      tab: 'Payouts',
      connections: [
        { marketplace: 'clipping', status: 'self_reported', last_checked_at: null },
        { marketplace: 'tryshoot', status: 'connected', last_checked_at: atMinutesAgo(5) },
        { marketplace: 'promotefun', status: 'connected', last_checked_at: atMinutesAgo(5) }
      ],
      payoutRows: [clippingRow, tryShootRow, promoteRow]
    })

    const body = text()
    expect(body).toContain(PAYOUT_SITE_SPECS.clipping.sync_reason!)
    expect(body).toContain(PAYOUT_SITE_SPECS.tryshoot.sync_reason!)
    expect(body).toContain(customReason)
  })
})

// ===========================================================================
// SITE-5: Hand-entered campaign intake and refusal preservation
// ===========================================================================

describe('SITE-5: Hand-entered campaign URL intake and refusal preservation', () => {
  it('pastedSource accepts HTTPS URLs with non-empty path on apex and www hosts and rejects HTTP, empty path, and look-alike hosts (seeded fast-check)', () => {
    const validHosts: ReadonlyArray<[string, 'clipping' | 'tryshoot' | 'promotefun']> = [
      ['clipping.net', 'clipping'],
      ['www.clipping.net', 'clipping'],
      ['tryshoot.com', 'tryshoot'],
      ['www.tryshoot.com', 'tryshoot'],
      ['promote.fun', 'promotefun'],
      ['www.promote.fun', 'promotefun']
    ]

    const segArb = fc.stringMatching(/^[a-zA-Z0-9_-]{1,16}$/)

    fc.assert(
      fc.property(
        fc.constantFrom(...validHosts),
        fc.integer({ min: 0, max: 0x7fffffff }),
        segArb,
        fc.option(segArb, { nil: undefined }),
        ([host, expected], mask, seg1, seg2) => {
          const scheme = (mask & 1) === 1 ? 'HTTPS' : 'https'
          const casedHost = randomCase(host, mask >>> 1)
          const path = seg2 ? `/${seg1}/${seg2}` : `/${seg1}`
          expect(pastedSource(`${scheme}://${casedHost}${path}`)).toBe(expected)
        }
      ),
      { seed: SEED, numRuns: 300 }
    )

    fc.assert(
      fc.property(fc.constantFrom(...validHosts), segArb, ([host], seg) => {
        expect(pastedSource(`http://${host}/${seg}`)).toBeNull()
        expect(pastedSource(`HTTP://${host.toUpperCase()}/${seg}`)).toBeNull()
      }),
      { seed: SEED, numRuns: 100 }
    )

    const nearMisses = [
      'https://clipping.net',
      'https://clipping.net/',
      'https://clipping.net///',
      'https://clipping.net/?ref=home',
      'https://tryshoot.com',
      'https://tryshoot.com/',
      'https://www.tryshoot.com/#top',
      'https://promote.fun/',
      'https://evil-clipping.net/c/1',
      'https://clipping.net.evil.com/c/1',
      'https://sub.clipping.net/c/1',
      'https://clipping.com/c/1',
      'https://tryshoot.net/c/1',
      'https://mytryshoot.com/c/1',
      'https://tryshoot.com.evil.com/c/1',
      'https://app.tryshoot.com/c/1',
      'https://promote.fun.evil.com/c/1',
      'https://promotefun.com/c/1',
      'https://clipping.net' + '@' + 'evil.com/c/1',
      'https://user:pass' + '@' + 'tryshoot.com/c/1',
      'https://clipping.net:8443/c/1',
      'https://evil.com/https://clipping.net/c/1',
      'ftp://clipping.net/c/1',
      'javascript:alert(1)//clipping.net/c/1'
    ]
    for (const bad of nearMisses) {
      expect(pastedSource(bad), `expected rejection for ${bad}`).toBeNull()
    }
  })

  it('PastedCampaignSheet submits CLIPPING and Try Shoot campaigns directly via campaign-add and surfaces bot gambling refusals', async () => {
    const { user, campaignAddCalls } = await openAppWithSites({
      tab: 'Campaigns',
      botHooks: {
        'campaign-add': (fl) => {
          if (String(fl.title ?? '').toLowerCase().includes('casino') || String(fl.rules ?? '').toLowerCase().includes('betting')) {
            return { ok: false, code: 'refused', error: 'Gambling, casino, and betting campaigns are not allowed.' }
          }
          return {
            ok: true,
            id: `${fl.source}:1`,
            key: `${fl.source}:1`,
            source: fl.source,
            title: fl.title || 'Creator Campaign',
            url: fl.url,
            status: 'joined'
          }
        }
      }
    })

    // 1. Add a CLIPPING campaign directly in one save (no extra confirmation dialog)
    await user.click(screen.getByRole('button', { name: 'Add a campaign' }))
    const dlg1 = await screen.findByRole('dialog', { name: 'Add a campaign' })
    fireEvent.change(within(dlg1).getByLabelText(/Campaign link/i), {
      target: { value: 'https://clipping.net/c/creator-launch' }
    })
    fireEvent.change(within(dlg1).getByLabelText('Campaign text'), {
      target: {
        value: 'Title: Creator Launch\nPlatforms: YouTube, TikTok\nCPM: $2.00\nMinimum views: 1,000\n\nClip honest stories from the launch stream.'
      }
    })
    await user.click(within(dlg1).getByRole('button', { name: 'Save campaign' }))
    await waitFor(() => expect(campaignAddCalls.length).toBe(1))
    expect(campaignAddCalls[0]).toContain('--source')
    expect(campaignAddCalls[0][campaignAddCalls[0].indexOf('--source') + 1]).toBe('clipping')
    expect(campaignAddCalls[0][campaignAddCalls[0].indexOf('--url') + 1]).toBe('https://clipping.net/c/creator-launch')

    // 2. Reject a look-alike/http link without calling campaign-add
    await user.click(screen.getByRole('button', { name: 'Add a campaign' }))
    const dlg2 = await screen.findByRole('dialog', { name: 'Add a campaign' })
    fireEvent.change(within(dlg2).getByLabelText(/Campaign link/i), {
      target: { value: 'http://clipping.net/c/insecure' }
    })
    fireEvent.change(within(dlg2).getByLabelText('Campaign text'), {
      target: { value: 'Title: Insecure Link\nPlatforms: YouTube\nCPM: $2.00\n\nNormal rules.' }
    })
    const saveBtn2 = within(dlg2).getByRole('button', { name: 'Save campaign' }) as HTMLButtonElement
    if (!saveBtn2.disabled) {
      await user.click(saveBtn2)
      await settle(40)
    }
    expect(campaignAddCalls.length).toBe(1)

    // 3. Submit a Try Shoot campaign that the bot refuses for gambling/betting -> refusal shown plainly
    fireEvent.change(within(dlg2).getByLabelText(/Campaign link/i), {
      target: { value: 'https://tryshoot.com/c/casino-promo' }
    })
    fireEvent.change(within(dlg2).getByLabelText('Campaign text'), {
      target: { value: 'Title: Online Casino Promo\nPlatforms: YouTube\nCPM: $5.00\n\nPromote sports betting odds.' }
    })
    await user.click(within(dlg2).getByRole('button', { name: 'Save campaign' }))
    await waitFor(() => {
      expect(within(dlg2).getByText(/Gambling, casino, and betting campaigns are not allowed/i)).toBeTruthy()
    })
  })
})

// ===========================================================================
// SITE-6: Verified payout facts on Payouts
// ===========================================================================

describe('SITE-6: Verified payout facts for CLIPPING and Try Shoot', () => {
  it('PAYOUT_SITE_SPECS.clipping records verified payout facts and constraints', () => {
    const c = PAYOUT_SITE_SPECS.clipping
    expect(c.min_payout_usd).toBe(0)
    expect(c.min_confirmed).toBe(true)
    expect(c.bot_browser_allowed).toBe(false)
    expect(c.checked_on).toBe('2026-12-29')
    expect(c.url_confirmed).toBe(false)

    const allNotes = [c.setup_note, c.cadence_note, c.fee_note, c.timing_note, c.sync_reason]
      .filter(Boolean)
      .join(' ')
    expect(allNotes).toMatch(/Discord/i)
    expect(allNotes).toMatch(/PayPal/i)
    expect(allNotes).toMatch(/USDT/i)
    expect(allNotes).toMatch(/USDC/i)
    expect(allNotes).toMatch(/Ethereum/i)
    expect(allNotes).toMatch(/1,000/)
    expect(allNotes).toMatch(/per-campaign|campaign/i)
  })

  it('PAYOUT_SITE_SPECS.tryshoot records verified payout facts and constraints', () => {
    const t = PAYOUT_SITE_SPECS.tryshoot
    expect(t.min_payout_usd).toBe(10)
    expect(t.min_confirmed).toBe(true)
    expect(t.bot_browser_allowed).toBe(true)
    expect(t.checked_on).toBe('2026-12-29')
    expect(t.url_confirmed).toBe(false)

    const allNotes = [t.setup_note, t.cadence_note, t.fee_note, t.timing_note, t.sync_reason]
      .filter(Boolean)
      .join(' ')
    expect(allNotes).toMatch(/Google/i)
    expect(allNotes).toMatch(/username/i)
    expect(allNotes).toMatch(/birthday/i)
    expect(allNotes).toMatch(/Wise/i)
    expect(allNotes).toMatch(/USDT/i)
    expect(allNotes).toMatch(/Ethereum/i)
    expect(allNotes).toMatch(/Didit/i)
    expect(allNotes).toMatch(/18\+/)
    expect(allNotes).toMatch(/7%/)
    expect(allNotes).toMatch(/10-day|10 day/i)
    expect(allNotes).toMatch(/30-minute|30 minute/i)
  })

  it('fmtPayoutFactsLine formats min_payout_usd === 0 as "No dollar minimum" and positive mins with dollar amount (seeded fast-check)', () => {
    const lineZero = fmtPayoutFactsLine({
      min_payout_usd: 0,
      cadence_note: PAYOUT_SITE_SPECS.clipping.cadence_note,
      fee_note: PAYOUT_SITE_SPECS.clipping.fee_note,
      button_label: PAYOUT_SITE_SPECS.clipping.button_label
    })
    expect(lineZero).toContain('No dollar minimum')

    const lineTen = fmtPayoutFactsLine({
      min_payout_usd: 10,
      cadence_note: PAYOUT_SITE_SPECS.tryshoot.cadence_note,
      fee_note: PAYOUT_SITE_SPECS.tryshoot.fee_note,
      button_label: PAYOUT_SITE_SPECS.tryshoot.button_label
    })
    expect(lineTen).toMatch(/\$10/)
    expect(lineTen).not.toContain('No dollar minimum')

    fc.assert(
      fc.property(fc.integer({ min: 1, max: 500 }), (minUsd) => {
        const line = fmtPayoutFactsLine({
          min_payout_usd: minUsd,
          cadence_note: null,
          fee_note: null,
          button_label: null
        })
        expect(line).not.toBeNull()
        expect(line!).not.toContain('No dollar minimum')
        expect(line!).toContain(`$${minUsd}`)
      }),
      { seed: SEED, numRuns: 100 }
    )
  })

  it('Clips > Payouts renders "No dollar minimum" for CLIPPING and $10 / 7% facts for Try Shoot', async () => {
    await openAppWithSites({
      tab: 'Payouts',
      connections: [
        { marketplace: 'clipping', status: 'self_reported', last_checked_at: null },
        { marketplace: 'tryshoot', status: 'connected', last_checked_at: atMinutesAgo(4) }
      ],
      payoutRows: [makePayoutRow('clipping', { read: false }), makePayoutRow('tryshoot', { read: false })]
    })

    const body = text()
    expect(body).toContain('No dollar minimum')
    expect(body).toMatch(/\$10/)
    expect(body).toMatch(/7%/)
  })
})

// ===========================================================================
// SITE-7: Ready-to-paste hand-in link with campaign name and 30-minute countdown
// ===========================================================================

describe('SITE-7: ReadyForYou ready-to-paste hand-in link and live 30-minute countdown', () => {
  it('performs 0 automatic hand-ins, shows campaign name + post link + 3 actions, and ticks live right from 30 minutes until expiry without blocking', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false })
    const startMs = Date.parse('2026-12-29T18:00:00.000Z')
    vi.setSystemTime(startMs)

    const deadlineIso = new Date(startMs + 30 * 60_000).toISOString()
    const clip = makeHandInClip({
      id: 'ts-clip-30m',
      marketplace: 'tryshoot',
      campaign: 'Shoot Founder Podcast',
      post_url: 'https://youtube.com/shorts/SHOOT_EXACT_30',
      campaign_url: 'https://tryshoot.com/campaigns/founder-pod',
      hand_in_required: true,
      handed_in: false,
      hand_in_window_minutes: 30,
      hand_in_deadline_at: deadlineIso,
      hand_in_seconds_left: 1800,
      hand_in_expired: false
    })

    const bridge = installReadyBridge([clip])
    render(<ReadyHost />)

    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })

    // Zero automatic hand-ins on mount
    expect(bridge.calls.filter((c) => c.verb === 'campaign-handed-in')).toHaveLength(0)

    expect(screen.getByText('Shoot Founder Podcast')).toBeTruthy()
    expect(screen.getByText('https://youtube.com/shorts/SHOOT_EXACT_30')).toBeTruthy()
    const copyBtn = screen.getByRole('button', { name: 'Copy post link' }) as HTMLButtonElement
    const openBtn = screen.getByRole('button', { name: 'Open campaign' }) as HTMLButtonElement
    const doneBtn = screen.getByRole('button', { name: 'I handed it in' }) as HTMLButtonElement
    expect(copyBtn.disabled).toBe(false)
    expect(openBtn.disabled).toBe(false)
    expect(doneBtn.disabled).toBe(false)

    // Right at 30 minutes
    const atStart = document.body.textContent ?? ''
    expect(atStart).toMatch(/30:00|30m\s*00s|30\s*min/i)

    // Advance 61 seconds -> countdown ticks down live
    await act(async () => {
      vi.advanceTimersByTime(61_000)
    })
    const after61s = document.body.textContent ?? ''
    expect(after61s).toMatch(/28:59|28m\s*59s|28\s*min/i)

    // Advance right past the 30-minute boundary -> expired-window notice with zero blocking hold
    await act(async () => {
      vi.advanceTimersByTime(1740 * 1000)
    })
    const expiredText = document.body.textContent ?? ''
    expect(expiredText).toMatch(/expired|window.*passed|ended|past/i)

    expect(copyBtn.disabled).toBe(false)
    expect(openBtn.disabled).toBe(false)
    expect(doneBtn.disabled).toBe(false)

    fireEvent.click(copyBtn)
    await act(async () => { await Promise.resolve() })
    expect(bridge.copiedTexts).toEqual(['https://youtube.com/shorts/SHOOT_EXACT_30'])

    fireEvent.click(openBtn)
    await act(async () => { await Promise.resolve() })
    expect(bridge.openedUrls).toEqual(['https://tryshoot.com/campaigns/founder-pod'])

    expect(bridge.calls.filter((c) => c.verb === 'campaign-handed-in')).toHaveLength(0)

    fireEvent.click(doneBtn)
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(bridge.calls.filter((c) => c.verb === 'campaign-handed-in')).toHaveLength(1)
  })

  it('CLIPPING hand-in box shows campaign name, post link, and actions with NO 30-minute countdown', async () => {
    const clip = makeHandInClip({
      id: 'clipping-handin-1',
      marketplace: 'clipping',
      campaign: 'CLIPPING Creator Show',
      post_url: 'https://youtube.com/shorts/CLIPPING_POST_1',
      campaign_url: 'https://clipping.net/c/creator-show',
      hand_in_required: true,
      handed_in: false,
      hand_in_window_minutes: null,
      hand_in_deadline_at: null,
      hand_in_seconds_left: null,
      hand_in_expired: false
    })

    const bridge = installReadyBridge([clip])
    render(<ReadyHost />)

    expect(await screen.findByText('CLIPPING Creator Show')).toBeTruthy()
    expect(screen.getByText('https://youtube.com/shorts/CLIPPING_POST_1')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Copy post link' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Open campaign' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'I handed it in' })).toBeTruthy()
    expect(document.body.textContent ?? '').not.toMatch(/30:00|30-minute|window expired/i)
    expect(bridge.calls.filter((c) => c.verb === 'campaign-handed-in')).toHaveLength(0)
  })
})

// ===========================================================================
// SITE-8: CLIPPING bot-browser prohibition and user-confirmed status
// ===========================================================================

describe('SITE-8: CLIPPING bot-browser prohibition and user-confirmed status', () => {
  it('ConnectSetup excludes CLIPPING even after expanding Marketplace sign-in, and chat connect_platform refuses clipping and its aliases', async () => {
    installConnectSetupTauriMock()
    await refreshBotApp()
    const user = userEvent.setup()
    render(<ConnectSetup />)

    await user.click(screen.getByRole('button', { name: /Marketplace sign-in/i }))
    await screen.findByRole('article', { name: /Try Shoot/i })
    expect(screen.queryByRole('article', { name: /CLIPPING/i })).toBeNull()

    const state = makeLiveState()
    for (const variant of ['clipping', 'CLIPPING', 'clipping.net', '  Clipping.Net  ']) {
      const res = validateToolCall(
        { name: 'connect_platform', args: { marketplace: variant } },
        state
      )
      expect(res.ok, `connect_platform should refuse ${variant}`).toBe(false)
    }
  })

  it('Opening CLIPPING from Campaigns Logins opens https://clipping.net/c/discover in normal browser, never calls connect_marketplace, and "I am connected" sets self_reported', async () => {
    const { user, openedUrls, connectCalls, selfConfirmCalls } = await openAppWithSites({
      tab: 'Campaigns',
      marketplaces: [
        { name: 'clipster', new_clips: true },
        { name: 'clipping', new_clips: true, bot_browser_allowed: false, sync_supported: false },
        { name: 'tryshoot', new_clips: true, bot_browser_allowed: true, sync_supported: false }
      ],
      connections: [
        { marketplace: 'clipping', status: 'not_connected', last_checked_at: null },
        { marketplace: 'tryshoot', status: 'not_connected', last_checked_at: null }
      ]
    })

    const panel = await openLoginsPanel(user)
    const clippingCard = findSiteContainer(panel, /^CLIPPING$/)

    const openBtn = within(clippingCard).getByRole('button', {
      name: /Open CLIPPING|Open in browser|Sign in|Open/i
    })
    await user.click(openBtn)
    await settle(40)

    expect(openedUrls).toContain('https://clipping.net/c/discover')
    expect(connectCalls.filter((c) => c.marketplace === 'clipping')).toHaveLength(0)

    const confirmBtn = within(clippingCard).getByRole('button', { name: /I am connected/i })
    await user.click(confirmBtn)
    await settle(60)

    expect(selfConfirmCalls.length).toBeGreaterThanOrEqual(1)
    expect(selfConfirmCalls[0].name).toBe('clipping')
    expect(selfConfirmCalls[0].confirmed).toBe('true')

    const updatedCard = findSiteContainer(panel, /^CLIPPING$/)
    expect(updatedCard.textContent).toContain('You said this is connected')
    expect(updatedCard.textContent).not.toContain('Signed in')
  })

  it('Opening CLIPPING from Clips > Payouts opens https://clipping.net/c/discover in normal browser and never calls connect_marketplace', async () => {
    const { user, openedUrls, connectCalls } = await openAppWithSites({
      tab: 'Payouts',
      connections: [{ marketplace: 'clipping', status: 'self_reported', last_checked_at: null }],
      payoutRows: [makePayoutRow('clipping', { read: false })]
    })

    const clippingRow = findSiteContainer(document.body, /^CLIPPING$/)
    const openBtn = within(clippingRow).getByRole('button', {
      name: /Open|Withdraw|Payouts|CLIPPING|Check/i
    })
    await user.click(openBtn)
    await settle(40)

    expect(openedUrls).toContain('https://clipping.net/c/discover')
    expect(connectCalls.filter((c) => c.marketplace === 'clipping')).toHaveLength(0)
  })
})
