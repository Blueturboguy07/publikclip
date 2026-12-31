// @vitest-environment jsdom
// Seeded fast-check property tests for UX100 to UX105 (one property test per rule, fixed seed).
// Written from the binding docs/INVARIANTS.md (UX100..UX105) and public types/signatures.
import { cleanup, screen, within } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterEach, describe, expect, it } from 'vitest'
import { api } from '../src/api'
import { createMockBridge } from '../src/accounts/bridge'
import { buildPreviewMarketplaces, type LinkPreviewPreset } from '../src/desk/marketplaceLinks'
import { mockBotApp, resetMockMarketplacesForPreview } from '../src/editor/mock'
import {
  atMinutesAgo,
  goTab,
  installUxBBridge,
  makeBaseDesk,
  open,
  settle,
  text,
  withAccounts
} from './ux-b-kit'
import type {
  BotMarketplaceSetting,
  MarketplaceConnection,
  MarketplaceLinkState,
  MarketplaceLinkedAccount,
  MarketplaceName
} from '../src/types'

afterEach(() => {
  cleanup()
  localStorage.clear()
})

const FC_SEED = 20261228
const ALL_MARKETS: readonly MarketplaceName[] = ['clipster', 'vyro', 'contentrewards']
const DISPLAY_NAME: Record<MarketplaceName, string> = {
  clipster: 'Clipster',
  vyro: 'Vyro',
  contentrewards: 'Content Rewards'
}
const ICON_CLASS: Record<MarketplaceLinkedAccount['platform'], string> = {
  youtube: 'acc-mark-yt',
  instagram: 'acc-mark-ig',
  tiktok: 'acc-mark-tt'
}
const STATE_LABEL: Record<MarketplaceLinkState, string> = {
  linked: 'Linked',
  reconnect: 'Reconnect',
  not_linked: 'Not linked',
  unknown: 'Not checked yet'
}
const NON_LINKED_RANK: Record<Exclude<MarketplaceLinkState, 'linked'>, number> = {
  reconnect: 0,
  not_linked: 1,
  unknown: 2
}
const EXPECTED_HELP: Record<MarketplaceName, string> = {
  clipster: 'In that window, open Profile, then click Connect.',
  vyro: 'In that window, open Settings, then click Connect Account.',
  contentrewards: 'In that window, click Connect next to your account.'
}

const linkStateArb = fc.constantFrom<MarketplaceLinkState>('linked', 'reconnect', 'not_linked', 'unknown')
const nonLinkedStateArb = fc.constantFrom<Exclude<MarketplaceLinkState, 'linked'>>('reconnect', 'not_linked', 'unknown')
const platformArb = fc.constantFrom<MarketplaceLinkedAccount['platform']>('youtube', 'instagram', 'tiktok')
const connStatusArb = fc.constantFrom<MarketplaceConnection['status']>(
  'connected',
  'unverified',
  'not_connected',
  'needs_login',
  'busy'
)
const handleArb = fc.stringMatching(/^[a-z][a-z0-9_]{2,10}$/)

const accountSpecArb = fc.array(
  fc.record({
    platform: platformArb,
    handle: handleArb,
    state: linkStateArb
  }),
  { minLength: 0, maxLength: 4 }
)

async function mountWithConfig(
  marketplaces: BotMarketplaceSetting[],
  connections: MarketplaceConnection[],
  startTab: 'Home' | 'Campaigns',
  postingById?: Record<string, boolean>
) {
  const store: BotMarketplaceSetting[] = marketplaces.map(m => ({
    ...m,
    accounts: m.accounts ? m.accounts.map(a => ({ ...a })) : []
  }))
  const connectCalls: Array<{ marketplace: string; accounts?: boolean }> = []
  const connReads: string[][] = []
  let bridgeHandle!: ReturnType<typeof installUxBBridge>

  const uniqueAccts = new Map<string, { id: string; platform: MarketplaceLinkedAccount['platform']; handle: string }>()
  for (const m of store) {
    for (const a of m.accounts ?? []) {
      if (!uniqueAccts.has(a.id)) uniqueAccts.set(a.id, { id: a.id, platform: a.platform, handle: a.handle })
    }
  }
  const botAccounts =
    uniqueAccts.size > 0
      ? [...uniqueAccts.values()].map(a => ({ ...a, state: 'connected' as const, active: true, posting: postingById?.[a.id] ?? true }))
      : [{ id: 'acc_default', platform: 'youtube' as const, handle: 'base_ch', state: 'connected' as const, active: true, posting: true }]

  const run = await open({}, fake => {
    withAccounts(botAccounts)(fake)
    fake.state.desk = makeBaseDesk({ campaigns: [] })
    bridgeHandle = installUxBBridge(fake, {
      profit: { enabled: true, profile: 'max', ranking: [] },
      connections
    })
    const origResearchTool = fake.answers['research_tool']
    fake.answers['research_tool'] = (args: { args?: string[] }) => {
      const argv = args?.args ?? []
      if (argv[0] === 'connections') connReads.push([...argv])
      return typeof origResearchTool === 'function' ? origResearchTool(args) : origResearchTool
    }
    fake.answers['marketplaces-get'] = () => ({
      ok: true,
      marketplaces: store.map(m => ({ ...m, accounts: m.accounts ? m.accounts.map(a => ({ ...a })) : [] }))
    })
    fake.answers['connect_marketplace'] = (args: { marketplace: string; accounts?: boolean }) => {
      connectCalls.push({ marketplace: args?.marketplace, accounts: args?.accounts })
      return null
    }
  })

  if (startTab === 'Campaigns') {
    await goTab(run.user, 'Campaigns')
    await settle(40)
    if (!document.querySelector('[data-testid="platforms-panel"]')) {
      await run.user.click(screen.getByRole('button', { name: /Platforms/i }))
      await settle(40)
    }
  } else {
    await goTab(run.user, 'Home')
    await settle(40)
  }

  return { ...run, store, connectCalls, connReads, emitTauriEvent: bridgeHandle.emitTauriEvent }
}

describe('Seeded fast-check property tests for UX100 to UX105', () => {
  it('UX105 property: preview mode presets stay in schema parity and preview connect works without Tauri', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.constantFrom<LinkPreviewPreset>('default', 'all-linked', 'two-unlinked', 'reconnect'),
        fc.constantFrom<MarketplaceName>(...ALL_MARKETS),
        async (preset, target) => {
          const prevTauri = (window as any).__TAURI_INTERNALS__
          const prevIsTauri = (window as any).isTauri
          delete (window as any).__TAURI_INTERNALS__
          const prevEvt = (window as any).__TAURI_EVENT_PLUGIN_INTERNALS__
          delete (window as any).isTauri
          delete (window as any).__TAURI_EVENT_PLUGIN_INTERNALS__
          try {
            const presetData = buildPreviewMarketplaces(preset)
            expect(presetData.map(m => m.name)).toEqual([...ALL_MARKETS])
            for (const row of presetData) {
              expect(typeof row.link_supported).toBe('boolean')
              expect('accounts_checked_at' in row).toBe(true)
              expect(Array.isArray(row.accounts)).toBe(true)
            }

            resetMockMarketplacesForPreview()
            const bridge = createMockBridge('demo')
            const bRes = await bridge.marketplacesGet!()
            expect(bRes.ok).toBe(true)

            await api.connectMarketplace(target, true)
            await settle(350)
            const after = (await mockBotApp('marketplaces-get', [])) as {
              ok: boolean
              marketplaces: BotMarketplaceSetting[]
            }
            const updated = after.marketplaces.find(m => m.name === target)!
            expect((updated.accounts ?? []).every(a => a.state === 'linked')).toBe(true)
          } finally {
            if (prevTauri !== undefined) (window as any).__TAURI_INTERNALS__ = prevTauri
      if (prevIsTauri !== undefined) (window as any).isTauri = prevIsTauri
          }
        }
      ),
      { seed: FC_SEED, numRuns: 4 }
    )
  }, 25000)

  it('UX100 property: link block visibility, non-linked icon+@handle+label, and state rank ordering', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.constantFrom<MarketplaceName>(...ALL_MARKETS),
        connStatusArb,
        fc.boolean(),
        accountSpecArb,
        async (target, status, newClips, rawSpecs) => {
          cleanup()
          localStorage.clear()
          const accounts: MarketplaceLinkedAccount[] = rawSpecs.map((r, i) => ({
            id: `u100_${i}`,
            platform: r.platform,
            handle: r.handle,
            state: r.state
          }))
          const marketplaces: BotMarketplaceSetting[] = ALL_MARKETS.map(name => ({
            name,
            new_clips: name === target ? newClips : false,
            link_supported: true,
            accounts_checked_at: accounts.some(a => a.state !== 'unknown') ? atMinutesAgo(5) : null,
            accounts: name === target ? accounts : []
          }))
          const connections: MarketplaceConnection[] = ALL_MARKETS.map(marketplace => ({
            marketplace,
            status: marketplace === target ? status : 'not_connected',
            last_checked_at: atMinutesAgo(5)
          }))

          await mountWithConfig(marketplaces, connections, 'Campaigns')
          const panel = document.querySelector<HTMLElement>('[data-testid="platforms-panel"]')!
          const signedIn = status === 'connected' || status === 'unverified'
          const shouldRender = signedIn && newClips && accounts.length > 0
          const block = within(panel).queryByTestId(`platform-links-${target}`)

          if (!shouldRender) {
            expect(block).toBeNull()
          } else {
            expect(block).not.toBeNull()
            const nonLinked = accounts.filter(a => a.state !== 'linked')
            const expectedOrder = [...nonLinked]
              .sort(
                (a, b) =>
                  NON_LINKED_RANK[a.state as Exclude<MarketplaceLinkState, 'linked'>] -
                  NON_LINKED_RANK[b.state as Exclude<MarketplaceLinkState, 'linked'>]
              )
              .map(a => `platform-link-row-${target}-${a.id}`)
            const renderedRows = [...block!.querySelectorAll<HTMLElement>(`[data-testid^="platform-link-row-${target}-"]`)]
            expect(renderedRows.map(r => r.getAttribute('data-testid'))).toEqual(expectedOrder)
            for (const a of nonLinked) {
              const row = within(block!).getByTestId(`platform-link-row-${target}-${a.id}`)
              expect(row.querySelector(`svg.${ICON_CLASS[a.platform]}`)).not.toBeNull()
              expect(text(row)).toContain(`@${a.handle}`)
              expect(text(row)).toContain(STATE_LABEL[a.state])
            }
          }
          cleanup()
        }
      ),
      { seed: FC_SEED, numRuns: 10 }
    )
  }, 30000)

  it('UX101 property: linked accounts collapse into "<N> linked" and all-linked renders nothing else', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.constantFrom<MarketplaceName>(...ALL_MARKETS),
        fc.array(linkStateArb, { minLength: 1, maxLength: 4 }),
        async (target, states) => {
          cleanup()
          localStorage.clear()
          const accounts: MarketplaceLinkedAccount[] = states.map((state, i) => ({
            id: `u101_${i}`,
            platform: (['youtube', 'instagram', 'tiktok'] as const)[i % 3],
            handle: `ch_${i}`,
            state
          }))
          const marketplaces: BotMarketplaceSetting[] = ALL_MARKETS.map(name => ({
            name,
            new_clips: name === target,
            link_supported: true,
            accounts_checked_at: atMinutesAgo(5),
            accounts: name === target ? accounts : []
          }))
          const connections: MarketplaceConnection[] = ALL_MARKETS.map(marketplace => ({
            marketplace,
            status: 'connected',
            last_checked_at: atMinutesAgo(5)
          }))

          await mountWithConfig(marketplaces, connections, 'Campaigns')
          const panel = document.querySelector<HTMLElement>('[data-testid="platforms-panel"]')!
          const block = within(panel).getByTestId(`platform-links-${target}`)
          const linkedCount = states.filter(s => s === 'linked').length
          const summary = within(block).queryByTestId(`platform-linked-summary-${target}`)

          if (linkedCount === 0) {
            expect(summary).toBeNull()
          } else {
            expect(summary).not.toBeNull()
            expect(text(summary!)).toBe(`${linkedCount} linked`)
          }
          // Linked accounts never get individual rows
          for (const a of accounts) {
            if (a.state === 'linked') {
              expect(within(block).queryByTestId(`platform-link-row-${target}-${a.id}`)).toBeNull()
            }
          }
          // All-linked renders nothing else
          if (linkedCount === states.length) {
            expect(within(block).queryByTestId(`platform-link-help-${target}`)).toBeNull()
            expect(within(block).queryAllByRole('button')).toHaveLength(0)
          }
          cleanup()
        }
      ),
      { seed: FC_SEED, numRuns: 10 }
    )
  }, 30000)

  it('UX102 property: one Link button per non-linked row and one site-specific help line on first row only', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.constantFrom<MarketplaceName>(...ALL_MARKETS),
        fc.array(nonLinkedStateArb, { minLength: 1, maxLength: 3 }),
        fc.boolean(),
        async (target, states, linkSupported) => {
          cleanup()
          localStorage.clear()
          const accounts: MarketplaceLinkedAccount[] = states.map((state, i) => ({
            id: `u102_${i}`,
            platform: (['youtube', 'instagram', 'tiktok'] as const)[i % 3],
            handle: `unlinked_${i}`,
            state
          }))
          const marketplaces: BotMarketplaceSetting[] = ALL_MARKETS.map(name => ({
            name,
            new_clips: name === target,
            link_supported: name === target ? linkSupported : true,
            accounts_checked_at: atMinutesAgo(5),
            accounts: name === target ? accounts : []
          }))
          const connections: MarketplaceConnection[] = ALL_MARKETS.map(marketplace => ({
            marketplace,
            status: 'connected',
            last_checked_at: atMinutesAgo(5)
          }))

          const run = await mountWithConfig(marketplaces, connections, 'Campaigns')
          const panel = document.querySelector<HTMLElement>('[data-testid="platforms-panel"]')!
          const block = within(panel).getByTestId(`platform-links-${target}`)

          const helps = within(block).getAllByTestId(`platform-link-help-${target}`)
          expect(helps).toHaveLength(1)
          expect(text(helps[0])).toBe(EXPECTED_HELP[target])
          const rows = [...block.querySelectorAll<HTMLElement>(`[data-testid^="platform-link-row-${target}-"]`)]
          expect(rows[0].contains(helps[0])).toBe(true)
          for (const extraRow of rows.slice(1)) {
            expect(extraRow.contains(helps[0])).toBe(false)
          }

          const linkBtns = within(block).queryAllByRole('button', { name: /^Link$/ })
          if (!linkSupported) {
            expect(linkBtns).toHaveLength(0)
          } else {
            expect(linkBtns).toHaveLength(states.length)
            await run.user.click(linkBtns[0])
            await settle(30)
            expect(run.connectCalls).toEqual([{ marketplace: target, accounts: true }])
          }
          cleanup()
        }
      ),
      { seed: FC_SEED, numRuns: 8 }
    )
  }, 30000)

  it('UX103 property: connection-event clears Linking... and automatically re-reads connections and marketplaces-get', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.constantFrom<MarketplaceName>(...ALL_MARKETS),
        fc.constantFrom<MarketplaceLinkState>('not_linked', 'reconnect'),
        async (target, initialState) => {
          cleanup()
          localStorage.clear()
          const accounts: MarketplaceLinkedAccount[] = [
            { id: 'u103_a', platform: 'youtube', handle: 'refresh_ch', state: initialState }
          ]
          const marketplaces: BotMarketplaceSetting[] = ALL_MARKETS.map(name => ({
            name,
            new_clips: name === target,
            link_supported: true,
            accounts_checked_at: atMinutesAgo(5),
            accounts: name === target ? accounts : []
          }))
          const connections: MarketplaceConnection[] = ALL_MARKETS.map(marketplace => ({
            marketplace,
            status: 'connected',
            last_checked_at: atMinutesAgo(5)
          }))

          const run = await mountWithConfig(marketplaces, connections, 'Campaigns')
          const panel = document.querySelector<HTMLElement>('[data-testid="platforms-panel"]')!
          const row = within(panel).getByTestId(`platform-link-row-${target}-u103_a`)
          const btn = within(row).getByRole('button', { name: /^Link$/ }) as HTMLButtonElement
          const mktBefore = run.fake.of('marketplaces-get').length
          const connBefore = run.connReads.length

          await run.user.click(btn)
          await settle(30)
          const busyBtn = within(
            within(panel).getByTestId(`platform-link-row-${target}-u103_a`)
          ).getByRole('button') as HTMLButtonElement
          expect(busyBtn.disabled).toBe(true)
          expect(text(busyBtn)).toBe('Linking...')

          const hit = run.store.find(m => m.name === target)!
          hit.accounts = [{ id: 'u103_a', platform: 'youtube', handle: 'refresh_ch', state: 'linked' }]
          await run.emitTauriEvent('connection-event', {
            marketplace: target,
            done: true,
            status: 'connected',
            accounts: true
          })
          await settle(60)

          expect(run.fake.of('marketplaces-get').length).toBeGreaterThan(mktBefore)
          expect(run.connReads.length).toBeGreaterThan(connBefore)
          expect(
            text(within(panel).getByTestId(`platform-linked-summary-${target}`))
          ).toBe('1 linked')
          cleanup()
        }
      ),
      { seed: FC_SEED, numRuns: 6 }
    )
  }, 30000)

  it('UX104 property: Home Needs you varies posting per account and checks named sites, order, excluded sites, and distinct count together', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.array(
          fc.record({
            platform: platformArb,
            posting: fc.boolean()
          }),
          { minLength: 1, maxLength: 4 }
        ),
        fc.record({
          clipster: fc.record({ on: fc.boolean(), status: connStatusArb, states: fc.tuple(linkStateArb, linkStateArb, linkStateArb, linkStateArb) }),
          vyro: fc.record({ on: fc.boolean(), status: connStatusArb, states: fc.tuple(linkStateArb, linkStateArb, linkStateArb, linkStateArb) }),
          contentrewards: fc.record({ on: fc.boolean(), status: connStatusArb, states: fc.tuple(linkStateArb, linkStateArb, linkStateArb, linkStateArb) })
        }),
        async (acctSpecs, spec) => {
          cleanup()
          localStorage.clear()
          const postingById: Record<string, boolean> = {}
          const sharedAccounts = acctSpecs.map((a, idx) => {
            const id = `shared_${idx}`
            postingById[id] = a.posting
            return { id, platform: a.platform, handle: `shared_h_${idx}`, posting: a.posting }
          })

          const marketplaces: BotMarketplaceSetting[] = ALL_MARKETS.map(name => ({
            name,
            new_clips: spec[name].on,
            link_supported: true,
            accounts_checked_at: atMinutesAgo(5),
            accounts: sharedAccounts.map((a, idx) => ({
              id: a.id,
              platform: a.platform,
              handle: a.handle,
              state: spec[name].states[idx]
            }))
          }))
          const connections: MarketplaceConnection[] = ALL_MARKETS.map(name => ({
            marketplace: name,
            status: spec[name].status,
            last_checked_at: spec[name].status === 'connected' || spec[name].status === 'unverified' ? atMinutesAgo(5) : null
          }))

          await mountWithConfig(marketplaces, connections, 'Home', postingById)

          const badIds = new Set<string>()
          const badSites: MarketplaceName[] = []
          for (const name of ALL_MARKETS) {
            const signedIn = spec[name].status === 'connected' || spec[name].status === 'unverified'
            if (!spec[name].on || !signedIn) continue
            const badHere = marketplaces
              .find(m => m.name === name)!
              .accounts!.filter(a => postingById[a.id] && (a.state === 'not_linked' || a.state === 'reconnect'))
            if (badHere.length > 0) {
              badSites.push(name)
              for (const a of badHere) badIds.add(a.id)
            }
          }

          const items = screen.queryAllByTestId('home-unlinked-need')
          if (badIds.size === 0) {
            expect(items).toHaveLength(0)
          } else {
            expect(items).toHaveLength(1)
            const needText = text(items[0])
            const names = badSites.map(s => DISPLAY_NAME[s])
            const sitePattern =
              names.length === 1
                ? names[0]
                : names.length === 2
                  ? `${names[0]}(, | and )${names[1]}`
                  : `${names[0]}, ${names[1]}(, and | and |, )${names[2]}`
            const titleRe =
              badIds.size === 1
                ? new RegExp(`Link 1 account on ${sitePattern}`)
                : new RegExp(`Link ${badIds.size} accounts on ${sitePattern}`)
            expect(needText).toMatch(titleRe)
            expect(needText).toContain('Clips from unlinked accounts cannot earn until linked.')
            for (const other of ALL_MARKETS) {
              if (!badSites.includes(other)) {
                expect(needText).not.toContain(DISPLAY_NAME[other])
              }
            }
          }
          cleanup()
        }
      ),
      { seed: FC_SEED, numRuns: 16 }
    )
  }, 45000)
})
