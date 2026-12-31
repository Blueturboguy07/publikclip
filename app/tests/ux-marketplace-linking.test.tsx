// @vitest-environment jsdom
// UX100 to UX105: Per-marketplace account link states inside the Platforms panel,
// collapsed "<N> linked" summary, per-unlinked-row Link button + single help line,
// automatic re-read on connection-event / Check, Home Needs you single summary line,
// and browser preview parity.
// Written from the binding docs/INVARIANTS.md (UX100..UX105) and public types/signatures.
import { act, cleanup, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it } from 'vitest'
import { api } from '../src/api'
import { createMockBridge } from '../src/accounts/bridge'
import { buildPreviewMarketplaces } from '../src/desk/marketplaceLinks'
import { mockBotApp, resetMockMarketplacesForPreview } from '../src/editor/mock'
import {
  atMinutesAgo,
  deferred,
  goTab,
  installUxBBridge,
  makeBaseDesk,
  open,
  settle,
  text,
  withAccounts
} from './ux-b-kit'
import type {
  BotAccount,
  BotMarketplaceSetting,
  MarketplaceConnection,
  MarketplaceLinkedAccount,
  MarketplaceName
} from '../src/types'

afterEach(() => {
  cleanup()
  localStorage.clear()
})

const ALL_MARKETS: readonly MarketplaceName[] = ['clipster', 'vyro', 'contentrewards']

const EXPECTED_HELP: Record<MarketplaceName, string> = {
  clipster: 'In that window, open Profile, then click Connect.',
  vyro: 'In that window, open Settings, then click Connect Account.',
  contentrewards: 'In that window, click Connect next to your account.'
}

function makeConnections(
  statuses: Partial<Record<MarketplaceName, MarketplaceConnection['status']>> = {}
): MarketplaceConnection[] {
  return ALL_MARKETS.map(marketplace => {
    const status = statuses[marketplace] ?? 'connected'
    return {
      marketplace,
      status,
      last_checked_at: status === 'connected' || status === 'unverified' ? atMinutesAgo(5) : null
    }
  })
}

function makeMarketplace(
  name: MarketplaceName,
  overrides: Partial<BotMarketplaceSetting> = {}
): BotMarketplaceSetting {
  return {
    name,
    new_clips: true,
    link_supported: true,
    accounts_checked_at: atMinutesAgo(10),
    accounts: [],
    ...overrides
  }
}

interface MountOpts {
  accounts?: Partial<BotAccount>[]
  marketplaces: BotMarketplaceSetting[]
  connections?: MarketplaceConnection[]
  startTab?: 'Home' | 'Campaigns'
  connectHandler?: (args: { marketplace: string; accounts?: boolean }) => unknown
  checkAccountsHandler?: (marketplace: string, store: BotMarketplaceSetting[]) => void
}

async function mountApp(opts: MountOpts) {
  const store: BotMarketplaceSetting[] = opts.marketplaces.map(m => ({
    ...m,
    accounts: m.accounts ? m.accounts.map(a => ({ ...a })) : undefined
  }))
  const connectCalls: Array<{ marketplace: string; accounts?: boolean }> = []
  const checkCalls: string[][] = []
  let bridgeHandle!: ReturnType<typeof installUxBBridge>

  const run = await open({}, fake => {
    const accts = opts.accounts ?? [
      { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'connected', active: true, posting: true },
      { id: 'ig_beta', platform: 'instagram', handle: 'beta_clips', state: 'connected', active: true, posting: true }
    ]
    withAccounts(accts)(fake)
    fake.state.desk = makeBaseDesk({ campaigns: [] })

    const conns = opts.connections ?? makeConnections()
    bridgeHandle = installUxBBridge(fake, {
      profit: { enabled: true, profile: 'max', ranking: [] },
      connections: conns
    })

    const origResearchTool = fake.answers['research_tool']
    fake.answers['research_tool'] = (args: { args?: string[] }) => {
      const argv = args?.args ?? []
      if (argv[0] === 'connections') {
        checkCalls.push([...argv])
        if (argv.includes('--check') && argv.includes('--accounts')) {
          const idx = argv.indexOf('--check')
          const target = argv[idx + 1]
          if (target) opts.checkAccountsHandler?.(target, store)
        }
      }
      return typeof origResearchTool === 'function' ? origResearchTool(args) : origResearchTool
    }

    fake.answers['marketplaces-get'] = () => ({
      ok: true,
      marketplaces: store.map(m => ({
        ...m,
        accounts: m.accounts ? m.accounts.map(a => ({ ...a })) : undefined
      }))
    })
    fake.answers['marketplaces-set'] = (fl: Record<string, string>) => {
      const hit = store.find(m => m.name === fl.name)
      if (hit) hit.new_clips = fl['new-clips'] === 'true'
      return {
        ok: true,
        marketplaces: store.map(m => ({
          ...m,
          accounts: m.accounts ? m.accounts.map(a => ({ ...a })) : undefined
        }))
      }
    }
    fake.answers['connect_marketplace'] = (args: { marketplace: string; accounts?: boolean }) => {
      connectCalls.push({ marketplace: args?.marketplace, accounts: args?.accounts })
      if (opts.connectHandler) return opts.connectHandler(args)
      return null
    }
  })

  if (opts.startTab === 'Campaigns') {
    await goTab(run.user, 'Campaigns')
    await settle(60)
  } else {
    await goTab(run.user, 'Home')
    await settle(60)
  }

  return {
    ...run,
    store,
    connectCalls,
    checkCalls,
    emitTauriEvent: bridgeHandle.emitTauriEvent,
    setConnections: bridgeHandle.setConnections
  }
}

async function ensurePlatformsPanelOpen(user: ReturnType<typeof userEvent.setup>) {
  if (!document.querySelector('[data-testid="platforms-panel"]')) {
    const btn = screen.getByRole('button', { name: /Platforms/i })
    await user.click(btn)
    await settle(60)
  }
  const panel = document.querySelector<HTMLElement>('[data-testid="platforms-panel"]')
  expect(panel).not.toBeNull()
  return panel!
}

// ---------------------------------------------------------------------------
// UX105: Browser preview mode parity and linkPreview presets without Tauri
// ---------------------------------------------------------------------------

describe('UX105: browser preview mode parity', () => {
  it('supports linkPreview presets and schema parity in bridge.ts and editor/mock.ts', async () => {
    const allLinked = buildPreviewMarketplaces('all-linked')
    expect(allLinked.map(m => m.name)).toEqual(['clipster', 'vyro', 'contentrewards'])
    for (const m of allLinked) {
      expect(typeof m.link_supported).toBe('boolean')
      expect('accounts_checked_at' in m).toBe(true)
      if (m.new_clips) expect((m.accounts ?? []).every(a => a.state === 'linked')).toBe(true)
    }

    const twoUnlinked = buildPreviewMarketplaces('two-unlinked')
    const twoStates = twoUnlinked.flatMap(m => (m.accounts ?? []).map(a => a.state))
    expect(twoStates.filter(s => s === 'not_linked').length).toBeGreaterThanOrEqual(2)

    const reconnectPreset = buildPreviewMarketplaces('reconnect')
    const reconStates = reconnectPreset.flatMap(m => (m.accounts ?? []).map(a => a.state))
    expect(reconStates).toContain('reconnect')
  })

  it('provides realistic linked, not_linked, and reconnect states without Tauri and links accounts via preview connect', async () => {
    const prevTauri = (window as any).__TAURI_INTERNALS__
    const prevIsTauri = (window as any).isTauri
    delete (window as any).__TAURI_INTERNALS__
    const prevEvt = (window as any).__TAURI_EVENT_PLUGIN_INTERNALS__
    delete (window as any).isTauri
    delete (window as any).__TAURI_EVENT_PLUGIN_INTERNALS__
    try {
      resetMockMarketplacesForPreview()

      const mockAns = (await mockBotApp('marketplaces-get', [])) as {
        ok: boolean
        marketplaces: BotMarketplaceSetting[]
      }
      expect(mockAns.ok).toBe(true)
      expect(mockAns.marketplaces.map(m => m.name)).toEqual(['clipster', 'vyro', 'contentrewards'])
      const allStatesMock = new Set(
        mockAns.marketplaces.flatMap(m => (m.accounts ?? []).map(a => a.state))
      )
      expect(allStatesMock.has('linked')).toBe(true)
      expect(allStatesMock.has('not_linked')).toBe(true)
      expect(allStatesMock.has('reconnect')).toBe(true)

      const bridge = createMockBridge('demo')
      const bridgeAns = await bridge.marketplacesGet!()
      expect(bridgeAns.ok).toBe(true)
      if (bridgeAns.ok) {
        expect(bridgeAns.marketplaces.map(m => m.name)).toEqual(['clipster', 'vyro', 'contentrewards'])
        const bridgeStates = new Set(
          bridgeAns.marketplaces.flatMap(m => (m.accounts ?? []).map(a => a.state))
        )
        expect(bridgeStates.has('linked')).toBe(true)
        expect(bridgeStates.has('not_linked')).toBe(true)
        expect(bridgeStates.has('reconnect')).toBe(true)
      }

      const actionable = mockAns.marketplaces.find(m =>
        (m.accounts ?? []).some(a => a.state === 'not_linked' || a.state === 'reconnect')
      )
      expect(actionable).toBeDefined()
      await api.connectMarketplace(actionable!.name, true)
      await settle(350)

      const afterAns = (await mockBotApp('marketplaces-get', [])) as {
        ok: boolean
        marketplaces: BotMarketplaceSetting[]
      }
      const afterMkt = afterAns.marketplaces.find(m => m.name === actionable!.name)!
      expect((afterMkt.accounts ?? []).length).toBeGreaterThan(0)
      expect((afterMkt.accounts ?? []).every(a => a.state === 'linked')).toBe(true)
    } finally {
      if (prevTauri !== undefined) (window as any).__TAURI_INTERNALS__ = prevTauri
      if (prevIsTauri !== undefined) (window as any).isTauri = prevIsTauri
      if (prevEvt !== undefined) (window as any).__TAURI_EVENT_PLUGIN_INTERNALS__ = prevEvt
    }
  })
})

// ---------------------------------------------------------------------------
// UX100 & UX101: Visibility, platform icon + @handle, state order, collapsed linked line
// ---------------------------------------------------------------------------

describe('UX100 & UX101: platform link rows, state ordering, and collapsed linked summary', () => {
  it('shows non-linked rows ordered reconnect -> not_linked -> unknown with icon + @handle, and collapses linked accounts into "<N> linked"', async () => {
    const run = await mountApp({
      accounts: [
        { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'connected', active: true, posting: true },
        { id: 'ig_beta', platform: 'instagram', handle: 'beta_clips', state: 'connected', active: true, posting: true },
        { id: 'tt_gamma', platform: 'tiktok', handle: 'gamma_clips', state: 'connected', active: true, posting: true },
        { id: 'yt_delta', platform: 'youtube', handle: 'delta_clips', state: 'connected', active: true, posting: true }
      ],
      connections: makeConnections({ clipster: 'connected', vyro: 'unverified', contentrewards: 'connected' }),
      marketplaces: [
        makeMarketplace('clipster', {
          // Deliberately unsorted input to verify reconnect -> not_linked -> unknown order
          accounts: [
            { id: 'yt_alpha', platform: 'youtube', handle: '@@alpha_clips', state: 'linked' },
            { id: 'yt_delta', platform: 'youtube', handle: '@delta_clips', state: 'unknown' },
            { id: 'ig_beta', platform: 'instagram', handle: 'beta_clips', state: 'not_linked' },
            { id: 'tt_gamma', platform: 'tiktok', handle: '@@gamma_clips', state: 'reconnect' }
          ]
        }),
        makeMarketplace('vyro', {
          accounts: [
            { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'not_linked' },
            { id: 'ig_beta', platform: 'instagram', handle: 'beta_clips', state: 'linked' }
          ]
        }),
        makeMarketplace('contentrewards', {
          accounts_checked_at: null,
          accounts: [
            { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'unknown' }
          ]
        })
      ],
      startTab: 'Campaigns'
    })

    const panel = await ensurePlatformsPanelOpen(run.user)

    // Clipster: linked account collapsed into "1 linked", non-linked rows in reconnect -> not_linked -> unknown order
    const clipBlock = within(panel).getByTestId('platform-links-clipster')
    expect(within(clipBlock).queryByTestId('platform-link-row-clipster-yt_alpha')).toBeNull()
    expect(text(within(clipBlock).getByTestId('platform-linked-summary-clipster'))).toBe('1 linked')

    const clipRows = clipBlock.querySelectorAll<HTMLElement>('[data-testid^="platform-link-row-clipster-"]')
    expect([...clipRows].map(r => r.getAttribute('data-testid'))).toEqual([
      'platform-link-row-clipster-tt_gamma',
      'platform-link-row-clipster-ig_beta',
      'platform-link-row-clipster-yt_delta'
    ])

    const rowTt = within(clipBlock).getByTestId('platform-link-row-clipster-tt_gamma')
    expect(rowTt.querySelector('svg.acc-mark-tt')).not.toBeNull()
    expect(text(rowTt)).toContain('@gamma_clips')
    expect(text(rowTt)).not.toContain('@@gamma_clips')
    expect(text(rowTt)).toContain('Reconnect')

    const rowIg = within(clipBlock).getByTestId('platform-link-row-clipster-ig_beta')
    expect(rowIg.querySelector('svg.acc-mark-ig')).not.toBeNull()
    expect(text(rowIg)).toContain('@beta_clips')
    expect(text(rowIg)).toContain('Not linked')

    const rowYtDelta = within(clipBlock).getByTestId('platform-link-row-clipster-yt_delta')
    expect(rowYtDelta.querySelector('svg.acc-mark-yt')).not.toBeNull()
    expect(text(rowYtDelta)).toContain('@delta_clips')
    expect(text(rowYtDelta)).toContain('Not checked yet')
    expect(text(rowYtDelta)).not.toMatch(/\bLinked\b/)
    expect(text(rowYtDelta)).not.toMatch(/Not linked/i)

    // Vyro: status "unverified" still renders block; alpha is Not linked, beta collapsed into "1 linked"
    const vyroBlock = within(panel).getByTestId('platform-links-vyro')
    expect(text(within(vyroBlock).getByTestId('platform-link-row-vyro-yt_alpha'))).toContain('Not linked')
    expect(within(vyroBlock).queryByTestId('platform-link-row-vyro-ig_beta')).toBeNull()
    expect(text(within(vyroBlock).getByTestId('platform-linked-summary-vyro'))).toBe('1 linked')

    // Content Rewards: unknown renders "Not checked yet", never "Linked" and never "Not linked"
    const crBlock = within(panel).getByTestId('platform-links-contentrewards')
    const crRow = within(crBlock).getByTestId('platform-link-row-contentrewards-yt_alpha')
    expect(text(crRow)).toContain('Not checked yet')
    expect(text(crRow)).not.toMatch(/\bLinked\b/)
    expect(text(crRow)).not.toMatch(/Not linked/i)
  })

  it('when every account on a site is linked, renders only "<N> linked" with no help line, no Link button, and no rows', async () => {
    const run = await mountApp({
      accounts: [
        { id: 'yt_1', platform: 'youtube', handle: 'one_ch', state: 'connected', active: true, posting: true },
        { id: 'ig_2', platform: 'instagram', handle: 'two_ch', state: 'connected', active: true, posting: true },
        { id: 'tt_3', platform: 'tiktok', handle: 'three_ch', state: 'connected', active: true, posting: true }
      ],
      connections: makeConnections(),
      marketplaces: [
        makeMarketplace('clipster', {
          accounts: [
            { id: 'yt_1', platform: 'youtube', handle: 'one_ch', state: 'linked' },
            { id: 'ig_2', platform: 'instagram', handle: 'two_ch', state: 'linked' },
            { id: 'tt_3', platform: 'tiktok', handle: 'three_ch', state: 'linked' }
          ]
        }),
        makeMarketplace('vyro', { accounts: [] }),
        makeMarketplace('contentrewards', { accounts: [] })
      ],
      startTab: 'Campaigns'
    })

    const panel = await ensurePlatformsPanelOpen(run.user)
    const clipBlock = within(panel).getByTestId('platform-links-clipster')
    expect(text(within(clipBlock).getByTestId('platform-linked-summary-clipster'))).toBe('3 linked')
    expect(clipBlock.querySelectorAll('[data-testid^="platform-link-row-"]')).toHaveLength(0)
    expect(within(clipBlock).queryByTestId('platform-link-help-clipster')).toBeNull()
    expect(within(clipBlock).queryAllByRole('button')).toHaveLength(0)
  })

  it('distinguishes two accounts with similar names and keeps separate states for the same handle on two platforms', async () => {
    const run = await mountApp({
      accounts: [
        { id: 'yt_sim1', platform: 'youtube', handle: 'clip_alpha', state: 'connected', active: true, posting: true },
        { id: 'yt_sim2', platform: 'youtube', handle: 'clip_alpha_2', state: 'connected', active: true, posting: true },
        { id: 'yt_same', platform: 'youtube', handle: 'same_creator', state: 'connected', active: true, posting: true },
        { id: 'ig_same', platform: 'instagram', handle: 'same_creator', state: 'connected', active: true, posting: true }
      ],
      connections: makeConnections(),
      marketplaces: [
        makeMarketplace('clipster', {
          accounts: [
            { id: 'yt_sim1', platform: 'youtube', handle: 'clip_alpha', state: 'linked' },
            { id: 'yt_sim2', platform: 'youtube', handle: 'clip_alpha_2', state: 'not_linked' },
            { id: 'yt_same', platform: 'youtube', handle: 'same_creator', state: 'linked' },
            { id: 'ig_same', platform: 'instagram', handle: 'same_creator', state: 'reconnect' }
          ]
        }),
        makeMarketplace('vyro', { accounts: [] }),
        makeMarketplace('contentrewards', { accounts: [] })
      ],
      startTab: 'Campaigns'
    })

    const panel = await ensurePlatformsPanelOpen(run.user)
    const clip = within(panel).getByTestId('platform-links-clipster')

    // The two linked accounts (clip_alpha + yt same_creator) collapse into "2 linked"
    expect(text(within(clip).getByTestId('platform-linked-summary-clipster'))).toBe('2 linked')
    expect(within(clip).queryByTestId('platform-link-row-clipster-yt_sim1')).toBeNull()
    expect(within(clip).queryByTestId('platform-link-row-clipster-yt_same')).toBeNull()

    // The unlinked similar handle and the instagram reconnect copy of same_creator each render their own row
    const sim2Row = within(clip).getByTestId('platform-link-row-clipster-yt_sim2')
    expect(sim2Row.querySelector('svg.acc-mark-yt')).not.toBeNull()
    expect(text(sim2Row)).toContain('@clip_alpha_2')
    expect(text(sim2Row)).toContain('Not linked')

    const igSameRow = within(clip).getByTestId('platform-link-row-clipster-ig_same')
    expect(igSameRow.querySelector('svg.acc-mark-ig')).not.toBeNull()
    expect(text(igSameRow)).toContain('@same_creator')
    expect(text(igSameRow)).toContain('Reconnect')
  })

  it('hides the account-linking block when signed out, switched off, or accounts are empty', async () => {
    const sample: MarketplaceLinkedAccount[] = [
      { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'not_linked' }
    ]
    const run = await mountApp({
      connections: makeConnections({
        clipster: 'not_connected',
        vyro: 'connected',
        contentrewards: 'connected'
      }),
      marketplaces: [
        makeMarketplace('clipster', { new_clips: true, accounts: sample }),
        makeMarketplace('vyro', { new_clips: false, accounts: sample }),
        makeMarketplace('contentrewards', { new_clips: true, accounts: [] })
      ],
      startTab: 'Campaigns'
    })

    const panel = await ensurePlatformsPanelOpen(run.user)
    expect(within(panel).queryByTestId('platform-links-clipster')).toBeNull()
    expect(within(panel).queryByTestId('platform-links-vyro')).toBeNull()
    expect(within(panel).queryByTestId('platform-links-contentrewards')).toBeNull()

    // Turning Vyro on makes its link block appear; turning it back off hides it again
    const vyroSwitch = within(panel).getByRole('switch', { name: /Vyro/i })
    await run.user.click(vyroSwitch)
    await settle(60)
    expect(within(panel).getByTestId('platform-links-vyro')).not.toBeNull()

    await run.user.click(vyroSwitch)
    await settle(60)
    expect(within(panel).queryByTestId('platform-links-vyro')).toBeNull()
  })
})

// ---------------------------------------------------------------------------
// UX102 & UX103: Per-row Link button, single help line on first row, busy state,
// automatic re-read on connection-event and on card Check click
// ---------------------------------------------------------------------------

describe('UX102 & UX103: per-row Link button, single help line, busy state, and automatic re-read', () => {
  it('renders one Link button per non-linked row, omits it when link_supported is false, and renders exactly one site-specific help line on the first unlinked row', async () => {
    const run = await mountApp({
      accounts: [
        { id: 'yt_1', platform: 'youtube', handle: 'first_ch', state: 'connected', active: true, posting: true },
        { id: 'ig_2', platform: 'instagram', handle: 'second_ch', state: 'connected', active: true, posting: true }
      ],
      connections: makeConnections(),
      marketplaces: [
        makeMarketplace('clipster', {
          accounts: [
            { id: 'yt_1', platform: 'youtube', handle: 'first_ch', state: 'reconnect' },
            { id: 'ig_2', platform: 'instagram', handle: 'second_ch', state: 'not_linked' }
          ]
        }),
        makeMarketplace('vyro', {
          accounts: [
            { id: 'yt_1', platform: 'youtube', handle: 'first_ch', state: 'not_linked' },
            { id: 'ig_2', platform: 'instagram', handle: 'second_ch', state: 'unknown' }
          ]
        }),
        makeMarketplace('contentrewards', {
          link_supported: false,
          accounts: [
            { id: 'yt_1', platform: 'youtube', handle: 'first_ch', state: 'not_linked' }
          ]
        })
      ],
      startTab: 'Campaigns'
    })

    const panel = await ensurePlatformsPanelOpen(run.user)

    for (const m of ['clipster', 'vyro'] as const) {
      const block = within(panel).getByTestId(`platform-links-${m}`)
      const linkBtns = within(block).getAllByRole('button', { name: /^Link$/ })
      expect(linkBtns).toHaveLength(2)

      // Exactly 1 help line, located inside the first unlinked row only
      const helps = within(block).getAllByTestId(`platform-link-help-${m}`)
      expect(helps).toHaveLength(1)
      expect(text(helps[0])).toBe(EXPECTED_HELP[m])
      const rows = block.querySelectorAll<HTMLElement>(`[data-testid^="platform-link-row-${m}-"]`)
      expect(rows[0].contains(helps[0])).toBe(true)
      expect(rows[1].contains(helps[0])).toBe(false)
    }

    // link_supported === false omits the Link button while still showing the row and help line
    const crBlock = within(panel).getByTestId('platform-links-contentrewards')
    expect(within(crBlock).queryAllByRole('button', { name: /^Link$/ })).toHaveLength(0)
    expect(text(within(crBlock).getByTestId('platform-link-help-contentrewards'))).toBe(EXPECTED_HELP.contentrewards)
  })

  it('clicking Link opens accounts page, disables button as Linking..., and connection-event automatically re-reads connections and marketplaces-get', async () => {
    const run = await mountApp({
      connections: makeConnections(),
      marketplaces: [
        makeMarketplace('clipster', {
          accounts: [
            { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'not_linked' }
          ]
        }),
        makeMarketplace('vyro', { accounts: [] }),
        makeMarketplace('contentrewards', { accounts: [] })
      ],
      startTab: 'Campaigns'
    })

    const panel = await ensurePlatformsPanelOpen(run.user)
    const row = within(panel).getByTestId('platform-link-row-clipster-yt_alpha')
    const btn = within(row).getByRole('button', { name: /^Link$/ }) as HTMLButtonElement

    const getCountBefore = run.fake.of('marketplaces-get').length
    const connCountBefore = run.checkCalls.length

    await run.user.click(btn)
    await settle(40)

    // Opens the site's account page inside the bot's existing signed-in browser profile
    expect(run.connectCalls).toEqual([{ marketplace: 'clipster', accounts: true }])
    const busyBtn = within(
      within(panel).getByTestId('platform-link-row-clipster-yt_alpha')
    ).getByRole('button') as HTMLButtonElement
    expect(busyBtn.disabled).toBe(true)
    expect(text(busyBtn)).toBe('Linking...')

    // Person finishes linking and closes the window -> connection-event fires
    run.store[0].accounts = [{ id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'linked' }]
    run.store[0].accounts_checked_at = new Date().toISOString()

    await run.emitTauriEvent('connection-event', {
      marketplace: 'clipster',
      done: true,
      status: 'connected',
      accounts: true
    })
    await settle(80)

    // Automatically re-read both connections and marketplaces-get with 0 additional clicks
    expect(run.fake.of('marketplaces-get').length).toBeGreaterThan(getCountBefore)
    expect(run.checkCalls.length).toBeGreaterThan(connCountBefore)

    // Unlinked row vanished and collapsed into "1 linked" with no help line and no Link button
    const clipBlock = within(panel).getByTestId('platform-links-clipster')
    expect(within(clipBlock).queryByTestId('platform-link-row-clipster-yt_alpha')).toBeNull()
    expect(text(within(clipBlock).getByTestId('platform-linked-summary-clipster'))).toBe('1 linked')
    expect(within(clipBlock).queryByTestId('platform-link-help-clipster')).toBeNull()
  })

  it('clicking Check on a marketplace card calls connections --check <name> --accounts and refreshes marketplaces-get', async () => {
    const run = await mountApp({
      connections: makeConnections(),
      marketplaces: [
        makeMarketplace('vyro', {
          accounts_checked_at: null,
          accounts: [
            { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'unknown' }
          ]
        }),
        makeMarketplace('clipster', { accounts: [] }),
        makeMarketplace('contentrewards', { accounts: [] })
      ],
      checkAccountsHandler: (mkt, store) => {
        const hit = store.find(m => m.name === mkt)
        if (hit && hit.accounts) {
          hit.accounts_checked_at = new Date().toISOString()
          hit.accounts = hit.accounts.map(a => ({ ...a, state: 'linked' }))
        }
      },
      startTab: 'Campaigns'
    })

    const panel = await ensurePlatformsPanelOpen(run.user)
    const vyroSwitch = within(panel).getByRole('switch', { name: /Vyro/i })
    const vyroCard = vyroSwitch.closest('li') as HTMLElement
    const checkBtn = within(vyroCard).getByRole('button', { name: /^Check$/ })
    const mktBefore = run.fake.of('marketplaces-get').length

    await run.user.click(checkBtn)
    await settle(80)

    expect(
      run.checkCalls.some(
        argv => argv.includes('--check') && argv.includes('vyro') && argv.includes('--accounts')
      )
    ).toBe(true)
    expect(run.fake.of('marketplaces-get').length).toBeGreaterThan(mktBefore)
    const vyroBlock = within(panel).getByTestId('platform-links-vyro')
    expect(text(within(vyroBlock).getByTestId('platform-linked-summary-vyro'))).toBe('1 linked')
  })

  it('clears busy state and recovers when connect_marketplace rejects', async () => {
    const gate = deferred<never>()
    const run = await mountApp({
      connections: makeConnections(),
      marketplaces: [
        makeMarketplace('vyro', {
          accounts: [
            { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'reconnect' }
          ]
        }),
        makeMarketplace('clipster', { accounts: [] }),
        makeMarketplace('contentrewards', { accounts: [] })
      ],
      connectHandler: () => gate.promise,
      startTab: 'Campaigns'
    })

    const panel = await ensurePlatformsPanelOpen(run.user)
    const row = within(panel).getByTestId('platform-link-row-vyro-yt_alpha')
    const btn = within(row).getByRole('button', { name: /^Link$/ }) as HTMLButtonElement
    await run.user.click(btn)
    await settle(30)
    expect(
      (within(within(panel).getByTestId('platform-link-row-vyro-yt_alpha')).getByRole('button') as HTMLButtonElement).disabled
    ).toBe(true)

    await act(async () => {
      gate.reject(new Error('Made-up: browser profile busy'))
    })
    await settle(80)

    const recoveredBtn = within(
      within(panel).getByTestId('platform-link-row-vyro-yt_alpha')
    ).getByRole('button', { name: /^Link$/ }) as HTMLButtonElement
    expect(recoveredBtn.disabled).toBe(false)
  })
})

// ---------------------------------------------------------------------------
// UX104: Home Needs you single-line summary, navigation, vanish on fix,
// unique account counting across sites, and posting-off accounts
// ---------------------------------------------------------------------------

describe('UX104: Home Needs you summary counts, navigation, vanish on fix, and posting-off accounts', () => {
  it('shows one summary line with exact count and marketplace order, navigates to Campaigns Platforms, and vanishes when fixed', async () => {
    const run = await mountApp({
      accounts: [
        { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'connected', active: true, posting: true },
        { id: 'ig_beta', platform: 'instagram', handle: 'beta_clips', state: 'connected', active: true, posting: true }
      ],
      connections: makeConnections({ clipster: 'connected', vyro: 'connected', contentrewards: 'connected' }),
      marketplaces: [
        makeMarketplace('clipster', {
          new_clips: true,
          accounts: [
            { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'not_linked' },
            { id: 'ig_beta', platform: 'instagram', handle: 'beta_clips', state: 'linked' }
          ]
        }),
        makeMarketplace('vyro', {
          new_clips: true,
          accounts: [
            { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'linked' },
            { id: 'ig_beta', platform: 'instagram', handle: 'beta_clips', state: 'reconnect' }
          ]
        }),
        makeMarketplace('contentrewards', {
          new_clips: false,
          accounts: [
            { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'not_linked' }
          ]
        })
      ],
      startTab: 'Home'
    })

    const needs = screen.getAllByTestId('home-unlinked-need')
    expect(needs).toHaveLength(1)
    const need = needs[0]
    expect(text(need)).toMatch(/Link 2 accounts on Clipster(, | and )Vyro/)
    expect(text(need)).toContain('Clips from unlinked accounts cannot earn until linked.')
    expect(text(need)).not.toContain('Content Rewards')

    const linkBtn = within(need).getByRole('button', { name: /^Link$/i })
    await run.user.click(linkBtn)
    await settle(80)
    expect(document.querySelector('[data-testid="platforms-panel"]')).not.toBeNull()

    run.store[0].accounts = [
      { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'linked' },
      { id: 'ig_beta', platform: 'instagram', handle: 'beta_clips', state: 'linked' }
    ]
    run.store[1].accounts = [
      { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'linked' },
      { id: 'ig_beta', platform: 'instagram', handle: 'beta_clips', state: 'linked' }
    ]
    await run.emitTauriEvent('connection-event', { marketplace: 'clipster', done: true, status: 'connected' })
    await settle(80)

    await goTab(run.user, 'Home')
    await settle(80)
    expect(screen.queryByTestId('home-unlinked-need')).toBeNull()
  })

  it('uses singular title for 1 account and does not trigger for unknown-only, turned-off, or signed-out sites', async () => {
    await mountApp({
      accounts: [
        { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'connected', active: true, posting: true }
      ],
      connections: makeConnections({ clipster: 'connected', vyro: 'not_connected', contentrewards: 'connected' }),
      marketplaces: [
        makeMarketplace('clipster', {
          new_clips: true,
          accounts: [{ id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'not_linked' }]
        }),
        makeMarketplace('vyro', {
          new_clips: true,
          accounts: [{ id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'not_linked' }]
        }),
        makeMarketplace('contentrewards', {
          new_clips: true,
          accounts_checked_at: null,
          accounts: [{ id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'unknown' }]
        })
      ],
      startTab: 'Home'
    })

    const need = screen.getByTestId('home-unlinked-need')
    expect(text(need)).toContain('Link 1 account on Clipster')
    expect(text(need)).not.toContain('Vyro')
    expect(text(need)).not.toContain('Content Rewards')
  })

  it('counts the same account unlinked on two sites as 1 account across both sites in marketplace order', async () => {
    await mountApp({
      accounts: [
        { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'connected', active: true, posting: true }
      ],
      connections: makeConnections(),
      marketplaces: [
        makeMarketplace('clipster', {
          new_clips: true,
          accounts: [{ id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'not_linked' }]
        }),
        makeMarketplace('vyro', {
          new_clips: true,
          accounts: [{ id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'reconnect' }]
        }),
        makeMarketplace('contentrewards', { new_clips: true, accounts: [] })
      ],
      startTab: 'Home'
    })

    const need = screen.getByTestId('home-unlinked-need')
    expect(text(need)).toMatch(/Link 1 account on Clipster(, | and )Vyro/)
  })

  it('counts accounts needing linking on an unverified marketplace identically to a connected one, while signed-out and switched-off sites add nothing', async () => {
    // Case A: single unverified enabled marketplace with an unlinked account -> counted just like connected
    await mountApp({
      accounts: [
        { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'connected', active: true, posting: true }
      ],
      connections: makeConnections({
        clipster: 'needs_login',
        vyro: 'unverified',
        contentrewards: 'unverified'
      }),
      marketplaces: [
        makeMarketplace('clipster', {
          new_clips: true,
          accounts: [{ id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'not_linked' }]
        }),
        makeMarketplace('vyro', {
          new_clips: true,
          accounts: [{ id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'not_linked' }]
        }),
        makeMarketplace('contentrewards', {
          new_clips: false,
          accounts: [{ id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'reconnect' }]
        })
      ],
      startTab: 'Home'
    })

    const needA = screen.getByTestId('home-unlinked-need')
    expect(text(needA)).toContain('Link 1 account on Vyro')
    expect(text(needA)).toContain('Clips from unlinked accounts cannot earn until linked.')
    expect(text(needA)).not.toContain('Clipster')
    expect(text(needA)).not.toContain('Content Rewards')

    cleanup()
    localStorage.clear()

    // Case B: connected Clipster + unverified Vyro combine cleanly; signed-out Content Rewards adds nothing
    await mountApp({
      accounts: [
        { id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'connected', active: true, posting: true },
        { id: 'ig_beta', platform: 'instagram', handle: 'beta_clips', state: 'connected', active: true, posting: true }
      ],
      connections: makeConnections({
        clipster: 'connected',
        vyro: 'unverified',
        contentrewards: 'not_connected'
      }),
      marketplaces: [
        makeMarketplace('clipster', {
          new_clips: true,
          accounts: [{ id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'not_linked' }]
        }),
        makeMarketplace('vyro', {
          new_clips: true,
          accounts: [{ id: 'ig_beta', platform: 'instagram', handle: 'beta_clips', state: 'reconnect' }]
        }),
        makeMarketplace('contentrewards', {
          new_clips: true,
          accounts: [{ id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'not_linked' }]
        })
      ],
      startTab: 'Home'
    })

    const needB = screen.getByTestId('home-unlinked-need')
    expect(text(needB)).toMatch(/Link 2 accounts on Clipster(, | and )Vyro/)
    expect(text(needB)).not.toContain('Content Rewards')
  })

  it('does not nag on Home when only unknown accounts exist or sites are switched off', async () => {
    await mountApp({
      connections: makeConnections(),
      marketplaces: [
        makeMarketplace('clipster', {
          new_clips: true,
          accounts_checked_at: null,
          accounts: [{ id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'unknown' }]
        }),
        makeMarketplace('vyro', {
          new_clips: false,
          accounts: [{ id: 'yt_alpha', platform: 'youtube', handle: 'alpha_clips', state: 'not_linked' }]
        }),
        makeMarketplace('contentrewards', { new_clips: true, accounts: [] })
      ],
      startTab: 'Home'
    })

    expect(screen.queryByTestId('home-unlinked-need')).toBeNull()
  })

  it('does not nag on Home about an account turned off for posting (active=false)', async () => {
    await mountApp({
      accounts: [
        { id: 'yt_paused', platform: 'youtube', handle: 'paused_channel', state: 'connected', active: false, posting: false }
      ],
      connections: makeConnections(),
      marketplaces: [
        makeMarketplace('clipster', { new_clips: true, accounts: [] }),
        makeMarketplace('vyro', { new_clips: true, accounts: [] }),
        makeMarketplace('contentrewards', { new_clips: true, accounts: [] })
      ],
      startTab: 'Home'
    })

    expect(screen.queryByTestId('home-unlinked-need')).toBeNull()
  })

  it('names only marketplaces with a posting account needing a link, excludes sites whose only unlinked accounts have posting off, and counts an account unlinked on both sites once while naming both', async () => {
    // Case 1: Clipster (site A) has a posting account needing a link; Vyro (site B) and Content Rewards
    // only have posting-off accounts needing a link -> names Clipster only, never Vyro or Content Rewards, count = 1.
    await mountApp({
      accounts: [
        { id: 'yt_on', platform: 'youtube', handle: 'live_creator', state: 'connected', active: true, posting: true },
        { id: 'ig_off', platform: 'instagram', handle: 'paused_ig', state: 'connected', active: true, posting: false },
        { id: 'tt_off', platform: 'tiktok', handle: 'paused_tt', state: 'connected', active: true, posting: false }
      ],
      connections: makeConnections({ clipster: 'connected', vyro: 'connected', contentrewards: 'connected' }),
      marketplaces: [
        makeMarketplace('clipster', {
          new_clips: true,
          accounts: [
            { id: 'yt_on', platform: 'youtube', handle: 'live_creator', state: 'not_linked' },
            { id: 'ig_off', platform: 'instagram', handle: 'paused_ig', state: 'not_linked' }
          ]
        }),
        makeMarketplace('vyro', {
          new_clips: true,
          accounts: [
            { id: 'yt_on', platform: 'youtube', handle: 'live_creator', state: 'linked' },
            { id: 'ig_off', platform: 'instagram', handle: 'paused_ig', state: 'not_linked' },
            { id: 'tt_off', platform: 'tiktok', handle: 'paused_tt', state: 'reconnect' }
          ]
        }),
        makeMarketplace('contentrewards', {
          new_clips: true,
          accounts: [
            { id: 'yt_on', platform: 'youtube', handle: 'live_creator', state: 'linked' },
            { id: 'tt_off', platform: 'tiktok', handle: 'paused_tt', state: 'not_linked' }
          ]
        })
      ],
      startTab: 'Home'
    })

    const need1 = screen.getByTestId('home-unlinked-need')
    expect(text(need1)).toContain('Link 1 account on Clipster')
    expect(text(need1)).toContain('Clips from unlinked accounts cannot earn until linked.')
    expect(text(need1)).not.toContain('Vyro')
    expect(text(need1)).not.toContain('Content Rewards')

    cleanup()
    localStorage.clear()

    // Case 2: Same posting account needs a link on both Clipster and Vyro (counted once, both sites named),
    // while Content Rewards only has a posting-off account needing a link (never named).
    await mountApp({
      accounts: [
        { id: 'yt_on', platform: 'youtube', handle: 'live_creator', state: 'connected', active: true, posting: true },
        { id: 'ig_off', platform: 'instagram', handle: 'paused_ig', state: 'connected', active: true, posting: false }
      ],
      connections: makeConnections({ clipster: 'connected', vyro: 'connected', contentrewards: 'connected' }),
      marketplaces: [
        makeMarketplace('clipster', {
          new_clips: true,
          accounts: [
            { id: 'yt_on', platform: 'youtube', handle: 'live_creator', state: 'not_linked' }
          ]
        }),
        makeMarketplace('vyro', {
          new_clips: true,
          accounts: [
            { id: 'yt_on', platform: 'youtube', handle: 'live_creator', state: 'reconnect' },
            { id: 'ig_off', platform: 'instagram', handle: 'paused_ig', state: 'not_linked' }
          ]
        }),
        makeMarketplace('contentrewards', {
          new_clips: true,
          accounts: [
            { id: 'yt_on', platform: 'youtube', handle: 'live_creator', state: 'linked' },
            { id: 'ig_off', platform: 'instagram', handle: 'paused_ig', state: 'not_linked' }
          ]
        })
      ],
      startTab: 'Home'
    })

    const need2 = screen.getByTestId('home-unlinked-need')
    expect(text(need2)).toMatch(/Link 1 account on Clipster(, | and )Vyro/)
    expect(text(need2)).not.toContain('Content Rewards')
  })

  it('does not nag on Home about an account with posting switched off (active=true, posting=false)', async () => {
    await mountApp({
      accounts: [
        { id: 'yt_off', platform: 'youtube', handle: 'posting_off_ch', state: 'connected', active: true, posting: false }
      ],
      connections: makeConnections(),
      marketplaces: [
        makeMarketplace('clipster', {
          new_clips: true,
          accounts: [{ id: 'yt_off', platform: 'youtube', handle: 'posting_off_ch', state: 'not_linked' }]
        }),
        makeMarketplace('vyro', { new_clips: true, accounts: [] }),
        makeMarketplace('contentrewards', { new_clips: true, accounts: [] })
      ],
      startTab: 'Home'
    })

    expect(screen.queryByTestId('home-unlinked-need')).toBeNull()
  })
})

