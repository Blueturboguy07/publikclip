// @vitest-environment jsdom
// UX54, UX97, UX98, UX99: Marketplace new-clips switches, Platforms N/M count and auto-open,
// unfair-rules skipped campaigns with Work anyway, marketplace-off campaigns with Turn on,
// suggestion exclusions, edge cases, and seeded fast-check property tests.
import { act, cleanup, screen, within } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterEach, describe, expect, it } from 'vitest'
import {
  atMinutesAgo,
  deferred,
  dialog,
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
  MarketplaceName,
  ProfitRankingItem
} from '../src/types'
import type { RawCampaign, RawExpectedAccount } from '../src/desk/types'

afterEach(cleanup)

const DISPLAY_LABEL: Record<MarketplaceName, string> = {
  clipster: 'Clipster',
  vyro: 'Vyro',
  contentrewards: 'Content Rewards'
}

const ALL_MARKETS: readonly MarketplaceName[] = ['clipster', 'vyro', 'contentrewards']

function freshMarketplaces(): BotMarketplaceSetting[] {
  return [
    { name: 'clipster', new_clips: true },
    { name: 'vyro', new_clips: true },
    { name: 'contentrewards', new_clips: false }
  ]
}

function camp(overrides: Partial<RawCampaign> = {}): RawCampaign {
  return {
    id: 'c1',
    key: 'clipster:c1',
    title: 'Made Up Show',
    source: 'clipster',
    status: 'joined',
    url: 'https://example.com/clipster/c1',
    cpm: { youtube: 1.5 },
    need: { youtube: 1000 },
    min_views: 1000,
    ready: 1,
    posted: 2,
    paused: false,
    closed: false,
    ...overrides
  }
}

function rankItem(overrides: Partial<ProfitRankingItem> = {}): ProfitRankingItem {
  return {
    key: 'clipster:c1',
    id: 'c1',
    title: 'Made Up Show',
    source: 'clipster',
    joined: true,
    rank: 1,
    usd_per_clip: 2.5,
    state: 'keep',
    measured: 8,
    needed: 5,
    reason: 'Steady payouts on Shorts.',
    ...overrides
  }
}

function defaultConnections(linked: MarketplaceName[] = []): MarketplaceConnection[] {
  const set = new Set<string>(linked)
  return [
    {
      marketplace: 'clipster',
      status: set.has('clipster') ? 'connected' : 'not_connected',
      last_checked_at: set.has('clipster') ? atMinutesAgo(5) : null
    },
    {
      marketplace: 'vyro',
      status: set.has('vyro') ? 'connected' : 'not_connected',
      last_checked_at: set.has('vyro') ? atMinutesAgo(5) : null
    },
    {
      marketplace: 'contentrewards',
      status: set.has('contentrewards') ? 'connected' : 'not_connected',
      last_checked_at: set.has('contentrewards') ? atMinutesAgo(5) : null
    }
  ]
}

interface OpenOpts {
  marketplaces?: BotMarketplaceSetting[] | null
  connections?: MarketplaceConnection[]
  expected?: RawExpectedAccount[]
  accounts?: { id: string; platform: 'youtube' | 'tiktok' | 'instagram'; handle: string }[]
  prepare?: (fake: any) => void
}

async function openCampaigns(
  campaigns: RawCampaign[],
  ranking: ProfitRankingItem[],
  opts: OpenOpts = {}
) {
  const store: BotMarketplaceSetting[] =
    opts.marketplaces === null
      ? []
      : (opts.marketplaces ?? freshMarketplaces()).map(m => ({ ...m }))

  const accList = opts.accounts ?? [
    { id: 'acc1', platform: 'youtube' as const, handle: 'Made Up Channel' }
  ]
  const run = await open({}, fake => {
    withAccounts(
      accList.map(a => ({ id: a.id, platform: a.platform, handle: a.handle, state: 'connected' as const, posting: true }))
    )(fake)
    fake.state.desk = makeBaseDesk({
      accounts: accList.map(a => ({ account: a.id, platform: a.platform, handle: a.handle, posts: 2, views: 4200, views_read: 2 })),
      post_plan: accList.map(a => ({ account: a.id, platform: a.platform, active: true })),
      campaigns,
      expected: opts.expected ?? [],
      sources: { clipster: { live: campaigns.length } }
    })
    installUxBBridge(fake, {
      profit: { enabled: true, profile: 'max', ranking },
      connections: opts.connections ?? defaultConnections()
    })

    if (opts.marketplaces !== null) {
      fake.answers['marketplaces-get'] = () => ({
        ok: true,
        marketplaces: store.map(m => ({ ...m }))
      })
      fake.answers['marketplaces-set'] = (fl: Record<string, string>) => {
        const name = fl.name
        const nextVal = fl['new-clips'] === 'true'
        const hit = store.find(m => m.name === name)
        if (hit) hit.new_clips = nextVal
        else store.push({ name, new_clips: nextVal })
        return { ok: true, marketplaces: store.map(m => ({ ...m })) }
      }
    }

    opts.prepare?.(fake)
  })
  await goTab(run.user, 'Campaigns')
  await settle(60)
  return { ...run, store }
}

function marketSwitch(name: MarketplaceName): HTMLButtonElement {
  return screen.getByRole('switch', { name: new RegExp(DISPLAY_LABEL[name], 'i') }) as HTMLButtonElement
}

function campaignRows(): HTMLElement[] {
  const ul = document.querySelector('ul.dk-rows')
  return ul ? [...ul.querySelectorAll<HTMLElement>(':scope > li')] : []
}

function findCampaignRow(title: string): HTMLElement {
  const row = campaignRows().find(li => text(li).includes(title))
  if (!row) throw new Error(`Campaign row "${title}" not found`)
  return row
}

function platformCards(): HTMLElement[] {
  return ALL_MARKETS.map(m => {
    const sw = marketSwitch(m)
    const card = sw.closest('li')
    if (!card) throw new Error(`Card for ${m} not found`)
    return card as HTMLElement
  })
}

function bestToJoinSection(): HTMLElement | null {
  return screen.queryByRole('region', { name: /Best open campaign to join/i })
}

function nextClipsSection(): HTMLElement | null {
  const heading = screen.queryByRole('heading', { name: /Next clips go to/i })
  return heading ? (heading.closest('section') as HTMLElement) : null
}

function suggestionTexts(): string[] {
  const out: string[] = []
  const best = bestToJoinSection()
  if (best) out.push(text(best))
  const next = nextClipsSection()
  if (next) out.push(text(next))
  return out
}

async function ensurePlatformsPanelOpen(user: { click: (el: Element) => Promise<void> }) {
  const btn = screen.getByRole('button', { name: /^Platforms \d+\/\d+$/i })
  if (btn.getAttribute('aria-expanded') !== 'true') {
    await user.click(btn)
    await settle(40)
  }
}

describe('UX54 & UX97: Platforms order, count, auto-open, and New clips switches', () => {
  it('shows marketplaces in display order with fresh defaults, Content Rewards warning, click and keyboard switch flips, and exact bot calls', async () => {
    const campaigns = [camp({ id: 'c1', key: 'clipster:c1', title: 'Live Clipster Show' })]
    const ranking = [rankItem({ key: 'clipster:c1', id: 'c1', title: 'Live Clipster Show' })]

    const { fake, user } = await openCampaigns(campaigns, ranking, {
      connections: defaultConnections([])
    })

    expect(fake.of('marketplaces-get').length).toBeGreaterThanOrEqual(1)

    // UX54: Platforms button counts only marketplaces turned on for new clips (0/2 on fresh install)
    const platBtn = screen.getByRole('button', { name: /^Platforms 0\/2$/i })
    expect(platBtn.getAttribute('aria-expanded')).toBe('true')

    // UX54: Display order is strictly Clipster, Vyro, Content Rewards
    const [clipCard, vyroCard, crCard] = platformCards()
    expect(clipCard.compareDocumentPosition(vyroCard) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(vyroCard.compareDocumentPosition(crCard) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()

    // UX97: Fresh switch states and Content Rewards warning line
    expect(marketSwitch('clipster').getAttribute('aria-checked')).toBe('true')
    expect(marketSwitch('vyro').getAttribute('aria-checked')).toBe('true')
    expect(marketSwitch('contentrewards').getAttribute('aria-checked')).toBe('false')
    expect(text(crCard)).toContain('Brands here can refuse clips after they earn.')

    // UX54: An off marketplace never gets the highlighted Sign in button
    const crSignIn = within(crCard).getByRole('button', { name: /Sign in/i })
    expect(crSignIn.className).not.toContain('dk-btn-main')
    const clipSignIn = within(clipCard).getByRole('button', { name: /Sign in/i })
    expect(clipSignIn.className).toContain('dk-btn-main')

    // Person clicks Content Rewards switch ON -> exact 1 call to marketplaces-set
    await user.click(marketSwitch('contentrewards'))
    await settle(60)
    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'contentrewards',
      'new-clips': 'true'
    })
    expect(marketSwitch('contentrewards').getAttribute('aria-checked')).toBe('true')
    expect(screen.getByRole('button', { name: /^Platforms 0\/3$/i })).toBeTruthy()

    // Person flips Vyro switch OFF using keyboard (Space) -> exact 1 new call
    const vyroSw = marketSwitch('vyro')
    vyroSw.focus()
    expect(document.activeElement).toBe(vyroSw)
    await user.keyboard(' ')
    await settle(60)
    expect(fake.of('marketplaces-set')).toHaveLength(2)
    expect(fake.flags(fake.of('marketplaces-set')[1].args)).toEqual({
      name: 'vyro',
      'new-clips': 'false'
    })
    expect(marketSwitch('vyro').getAttribute('aria-checked')).toBe('false')
    expect(screen.getByRole('button', { name: /^Platforms 0\/2$/i })).toBeTruthy()

    // Person flips Clipster switch OFF using keyboard (Enter) -> exact 1 new call;
    // now only Content Rewards is on, so off marketplaces never get highlighted Sign in
    const clipSw = marketSwitch('clipster')
    clipSw.focus()
    await user.keyboard('{Enter}')
    await settle(60)
    expect(fake.of('marketplaces-set')).toHaveLength(3)
    expect(fake.flags(fake.of('marketplaces-set')[2].args)).toEqual({
      name: 'clipster',
      'new-clips': 'false'
    })
    expect(marketSwitch('clipster').getAttribute('aria-checked')).toBe('false')
    expect(screen.getByRole('button', { name: /^Platforms 0\/1$/i })).toBeTruthy()
    const [clipAfter, vyroAfter, crAfter] = platformCards()
    expect(within(clipAfter).getByRole('button', { name: /Sign in/i }).className).not.toContain('dk-btn-main')
    expect(within(vyroAfter).getByRole('button', { name: /Sign in/i }).className).not.toContain('dk-btn-main')
    expect(within(crAfter).getByRole('button', { name: /Sign in/i }).className).toContain('dk-btn-main')
  })

  it('keeps an auto-opened Platforms panel open while the user flips switches inside it (UX54: stays open until user closes it or signs in)', async () => {
    const campaigns = [camp({ id: 'c1', key: 'clipster:c1', title: 'Stay Open Show' })]
    const ranking = [rankItem({ key: 'clipster:c1', id: 'c1', title: 'Stay Open Show' })]

    // Clipster is already linked but off; Content Rewards is on and unlinked -> 0/1 -> panel auto-opens
    const { fake, user } = await openCampaigns(campaigns, ranking, {
      connections: defaultConnections(['clipster']),
      marketplaces: [
        { name: 'clipster', new_clips: false },
        { name: 'vyro', new_clips: false },
        { name: 'contentrewards', new_clips: true }
      ]
    })

    expect(screen.getByRole('button', { name: /^Platforms 0\/1$/i }).getAttribute('aria-expanded')).toBe('true')

    // Person flips Clipster ON inside the auto-opened panel: user neither closed panel nor signed in
    await user.click(marketSwitch('clipster'))
    await settle(60)
    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'clipster',
      'new-clips': 'true'
    })
    expect(screen.getByRole('button', { name: /^Platforms 1\/2$/i }).getAttribute('aria-expanded')).toBe('true')
    expect(marketSwitch('clipster').getAttribute('aria-checked')).toBe('true')
  })

  it('keeps an auto-opened Platforms panel open when turning off the last active marketplace (0/1 to 0/0)', async () => {
    const campaigns = [camp({ id: 'c1', key: 'clipster:c1', title: 'Last On Show' })]
    const ranking = [rankItem({ key: 'clipster:c1', id: 'c1', title: 'Last On Show' })]

    const { fake, user } = await openCampaigns(campaigns, ranking, {
      connections: defaultConnections([]),
      marketplaces: [
        { name: 'clipster', new_clips: true },
        { name: 'vyro', new_clips: false },
        { name: 'contentrewards', new_clips: false }
      ]
    })

    expect(screen.getByRole('button', { name: /^Platforms 0\/1$/i }).getAttribute('aria-expanded')).toBe('true')

    await user.click(marketSwitch('clipster'))
    await settle(60)
    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'clipster',
      'new-clips': 'false'
    })
    expect(screen.getByRole('button', { name: /^Platforms 0\/0$/i }).getAttribute('aria-expanded')).toBe('true')
    expect(marketSwitch('clipster').getAttribute('aria-checked')).toBe('false')
  })

  it('handles a slow save with optimistic update, disabled switch while saving, and ignores a fast double-flip', async () => {
    const gate = deferred<any>()
    const campaigns = [camp({ id: 'c1', key: 'clipster:c1', title: 'Slow Toggle Show' })]
    const ranking = [rankItem({ key: 'clipster:c1', id: 'c1', title: 'Slow Toggle Show' })]

    const { fake, user } = await openCampaigns(campaigns, ranking, {
      connections: defaultConnections([]),
      prepare: f => {
        f.answers['marketplaces-set'] = () => gate.promise
      }
    })

    const crSw = marketSwitch('contentrewards')
    expect(crSw.getAttribute('aria-checked')).toBe('false')

    await user.click(crSw)
    await settle(15)
    expect(crSw.getAttribute('aria-checked')).toBe('true')
    expect(crSw.disabled || crSw.getAttribute('aria-disabled') === 'true').toBe(true)

    // Person tries to flip a second time quickly while saving -> ignored, still 1 bot call
    await user.click(crSw)
    await settle(15)
    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'contentrewards',
      'new-clips': 'true'
    })

    await act(async () => {
      gate.resolve({
        ok: true,
        marketplaces: [
          { name: 'clipster', new_clips: true },
          { name: 'vyro', new_clips: true },
          { name: 'contentrewards', new_clips: true }
        ]
      })
    })
    await settle(50)

    expect(crSw.disabled).toBe(false)
    expect(crSw.getAttribute('aria-checked')).toBe('true')
    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(screen.getByRole('button', { name: /^Platforms 0\/3$/i })).toBeTruthy()
  })

  it('reverts switch and shows an error alert when marketplaces-set answers ok: false or fails after a slow save', async () => {
    const gate = deferred<any>()
    let attempt = 0
    const campaigns = [camp({ id: 'c1', key: 'clipster:c1', title: 'Fail Save Show' })]
    const ranking = [rankItem({ key: 'clipster:c1', id: 'c1', title: 'Fail Save Show' })]

    const { fake, user } = await openCampaigns(campaigns, ranking, {
      connections: defaultConnections([]),
      prepare: f => {
        f.answers['marketplaces-set'] = () => {
          attempt += 1
          if (attempt === 1) {
            return { ok: false, code: 'write_failed', error: 'Settings file is read-only.' }
          }
          return gate.promise
        }
      }
    })

    // Case 1: immediate ok: false answer
    const crSw = marketSwitch('contentrewards')
    await user.click(crSw)
    await settle(60)

    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'contentrewards',
      'new-clips': 'true'
    })
    expect(crSw.getAttribute('aria-checked')).toBe('false')
    expect(screen.getByRole('button', { name: /^Platforms 0\/2$/i })).toBeTruthy()
    expect(text(screen.getByRole('alert'))).toContain('Settings file is read-only.')

    // Case 2: slow save that later answers ok: false (optimistic flip then revert)
    const vyroSw = marketSwitch('vyro')
    expect(vyroSw.getAttribute('aria-checked')).toBe('true')
    await user.click(vyroSw)
    await settle(15)
    expect(vyroSw.getAttribute('aria-checked')).toBe('false')

    await act(async () => {
      gate.resolve({ ok: false, code: 'bot_busy', error: 'Bot could not save marketplace.' })
    })
    await settle(50)

    expect(fake.of('marketplaces-set')).toHaveLength(2)
    expect(fake.flags(fake.of('marketplaces-set')[1].args)).toEqual({
      name: 'vyro',
      'new-clips': 'false'
    })
    expect(vyroSw.getAttribute('aria-checked')).toBe('true')
    expect(screen.getByRole('button', { name: /^Platforms 0\/2$/i })).toBeTruthy()
    expect(text(screen.getByRole('alert'))).toContain('Bot could not save marketplace.')
  })

  it('uses the new_clips boolean returned by the bot in marketplaces-set when it differs from the optimistic flip', async () => {
    const campaigns = [camp({ id: 'c1', key: 'clipster:c1', title: 'Authoritative Answer Show' })]
    const ranking = [rankItem({ key: 'clipster:c1', id: 'c1', title: 'Authoritative Answer Show' })]

    const { fake, user } = await openCampaigns(campaigns, ranking, {
      connections: defaultConnections(['clipster']),
      prepare: f => {
        f.answers['marketplaces-set'] = () => ({
          ok: true,
          marketplaces: [
            { name: 'clipster', new_clips: true },
            { name: 'vyro', new_clips: true },
            { name: 'contentrewards', new_clips: false }
          ]
        })
      }
    })

    await ensurePlatformsPanelOpen(user)
    const clipSw = marketSwitch('clipster')
    expect(clipSw.getAttribute('aria-checked')).toBe('true')

    await user.click(clipSw)
    await settle(60)

    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'clipster',
      'new-clips': 'false'
    })
    // Bot answered new_clips: true, so shown state must equal the bot answer
    expect(clipSw.getAttribute('aria-checked')).toBe('true')
    expect(screen.getByRole('button', { name: /^Platforms 1\/2$/i })).toBeTruthy()
  })

  it('handles an unknown marketplace name in marketplaces-get without breaking known switches, order, or Platforms count', async () => {
    const campaigns = [camp({ id: 'c1', key: 'clipster:c1', title: 'Known Market Show' })]
    const ranking = [rankItem({ key: 'clipster:c1', id: 'c1', title: 'Known Market Show' })]

    const { fake, user } = await openCampaigns(campaigns, ranking, {
      connections: defaultConnections([]),
      marketplaces: [
        { name: 'clipster', new_clips: true },
        { name: 'vyro', new_clips: false },
        { name: 'contentrewards', new_clips: true },
        { name: 'unknown_future_market', new_clips: true }
      ]
    })

    // Known marketplaces remain in exact display order with exact bot states
    const [clipCard, vyroCard, crCard] = platformCards()
    expect(clipCard.compareDocumentPosition(vyroCard) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(vyroCard.compareDocumentPosition(crCard) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(marketSwitch('clipster').getAttribute('aria-checked')).toBe('true')
    expect(marketSwitch('vyro').getAttribute('aria-checked')).toBe('false')
    expect(marketSwitch('contentrewards').getAttribute('aria-checked')).toBe('true')

    // Platforms count matches the number of rendered switches turned on
    const allSwitches = screen.getAllByRole('switch')
    const checkedCount = allSwitches.filter(s => s.getAttribute('aria-checked') === 'true').length
    expect(screen.getByRole('button', { name: new RegExp(`^Platforms 0/${checkedCount}$`, 'i') })).toBeTruthy()

    // Flipping a known switch still sends the exact bot call and updates the count by +1
    await user.click(marketSwitch('vyro'))
    await settle(60)
    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'vyro',
      'new-clips': 'true'
    })
    expect(marketSwitch('vyro').getAttribute('aria-checked')).toBe('true')
    expect(screen.getByRole('button', { name: new RegExp(`^Platforms 0/${checkedCount + 1}$`, 'i') })).toBeTruthy()
  })

  it('still works when an older bot lacks marketplaces-get or omits the marketplaces field', async () => {
    const campaigns = [
      camp({ id: 'c_open', key: 'clipster:c_open', title: 'Older Bot Open Show', source: 'clipster', status: 'not_joined' }),
      camp({ id: 'c_join', key: 'vyro:c_join', title: 'Older Bot Joined Show', source: 'vyro', status: 'joined' })
    ]
    const ranking = [
      rankItem({ key: 'clipster:c_open', id: 'c_open', title: 'Older Bot Open Show', source: 'clipster', joined: false, usd_per_clip: 3.0, rank: 1 }),
      rankItem({ key: 'vyro:c_join', id: 'c_join', title: 'Older Bot Joined Show', source: 'vyro', joined: true, usd_per_clip: 2.0, rank: 2 })
    ]

    // Subcase A: older bot returns unknown_verb
    await openCampaigns(campaigns, ranking, {
      marketplaces: null,
      connections: defaultConnections([])
    })
    expect(screen.getByRole('button', { name: /^Platforms 0\/2$/i })).toBeTruthy()
    expect(marketSwitch('clipster').getAttribute('aria-checked')).toBe('true')
    expect(marketSwitch('vyro').getAttribute('aria-checked')).toBe('true')
    expect(marketSwitch('contentrewards').getAttribute('aria-checked')).toBe('false')
    expect(findCampaignRow('Older Bot Open Show')).toBeTruthy()
    expect(findCampaignRow('Older Bot Joined Show')).toBeTruthy()

    // Subcase B: bot returns { ok: true } with missing marketplaces field
    await openCampaigns(campaigns, ranking, {
      marketplaces: null,
      connections: defaultConnections([]),
      prepare: f => {
        f.answers['marketplaces-get'] = () => ({ ok: true })
      }
    })
    expect(screen.getByRole('button', { name: /^Platforms 0\/2$/i })).toBeTruthy()
    expect(marketSwitch('clipster').getAttribute('aria-checked')).toBe('true')
    expect(marketSwitch('vyro').getAttribute('aria-checked')).toBe('true')
    expect(marketSwitch('contentrewards').getAttribute('aria-checked')).toBe('false')
    expect(findCampaignRow('Older Bot Open Show')).toBeTruthy()
  })

  it('when all three marketplaces are off: shows Platforms 0/0, does not auto-open, highlights no Sign in button, and makes no suggestions', async () => {
    const campaigns = [
      camp({ id: 'c_open', key: 'clipster:c_open', title: 'All Off Open Show', source: 'clipster', status: 'not_joined' }),
      camp({ id: 'c_join', key: 'vyro:c_join', title: 'All Off Joined Show', source: 'vyro', status: 'joined' })
    ]
    const ranking = [
      rankItem({ key: 'clipster:c_open', id: 'c_open', title: 'All Off Open Show', source: 'clipster', joined: false, usd_per_clip: 12.0, rank: 1 }),
      rankItem({ key: 'vyro:c_join', id: 'c_join', title: 'All Off Joined Show', source: 'vyro', joined: true, usd_per_clip: 9.0, rank: 2 })
    ]

    const { user } = await openCampaigns(campaigns, ranking, {
      connections: defaultConnections([]),
      marketplaces: [
        { name: 'clipster', new_clips: false },
        { name: 'vyro', new_clips: false },
        { name: 'contentrewards', new_clips: false }
      ]
    })

    const platBtn = screen.getByRole('button', { name: /^Platforms 0\/0$/i })
    expect(platBtn.getAttribute('aria-expanded')).not.toBe('true')
    expect(text()).not.toContain('Sign in directly on the site. We never see your password.')

    expect(bestToJoinSection()).toBeNull()
    expect(nextClipsSection()).toBeNull()

    await user.click(platBtn)
    await settle(40)
    for (const m of ALL_MARKETS) {
      expect(marketSwitch(m).getAttribute('aria-checked')).toBe('false')
    }
    for (const card of platformCards()) {
      const signInBtn = within(card).getByRole('button', { name: /Sign in/i })
      expect(signInBtn.className).not.toContain('dk-btn-main')
    }
  })
})

describe('UX98: Unfair rules campaigns stay skipped, show plain reasons, never suggested, and offer Work anyway', () => {
  it('shows all plain reasons for multiple unfair-rule codes, never suggests a blocked highest-payout campaign, and sends campaign-set --action work on Work anyway', async () => {
    const unfairOpen = camp({
      id: 'u_open',
      key: 'clipster:u_open',
      title: 'Jackpot Unfair Open',
      source: 'clipster',
      status: 'not_joined',
      blocked: 'unfair rules: engagement_minimum, low_engagement_ban, audience_demand'
    })
    const unfairJoined = camp({
      id: 'u_join',
      key: 'vyro:u_join',
      title: 'Jackpot Unfair Joined',
      source: 'vyro',
      status: 'joined',
      blocked: 'unfair rules: engagement_minimum, audience_demand'
    })
    const cleanOpen = camp({
      id: 'clean_open',
      key: 'clipster:clean_open',
      title: 'Clean Open Show',
      source: 'clipster',
      status: 'not_joined'
    })
    const cleanJoined = camp({
      id: 'clean_join',
      key: 'vyro:clean_join',
      title: 'Clean Joined Show',
      source: 'vyro',
      status: 'joined'
    })

    const ranking: ProfitRankingItem[] = [
      rankItem({ key: 'clipster:u_open', id: 'u_open', title: 'Jackpot Unfair Open', source: 'clipster', joined: false, usd_per_clip: 45.0, state: 'keep', rank: 1, reason: 'Huge rate.' }),
      rankItem({ key: 'vyro:u_join', id: 'u_join', title: 'Jackpot Unfair Joined', source: 'vyro', joined: true, usd_per_clip: 38.0, state: 'keep', rank: 2, reason: 'Huge rate.' }),
      rankItem({ key: 'clipster:clean_open', id: 'clean_open', title: 'Clean Open Show', source: 'clipster', joined: false, usd_per_clip: 1.9, state: 'keep', rank: 3, reason: 'Fair open terms.' }),
      rankItem({ key: 'vyro:clean_join', id: 'clean_join', title: 'Clean Joined Show', source: 'vyro', joined: true, usd_per_clip: 1.4, state: 'keep', rank: 4, reason: 'Fair joined terms.' })
    ]

    const { fake, user } = await openCampaigns(
      [unfairOpen, unfairJoined, cleanOpen, cleanJoined],
      ranking,
      { connections: defaultConnections(['clipster']) }
    )

    // Blocked highest-payout campaigns are never proposed
    const best = bestToJoinSection()
    expect(best).toBeTruthy()
    expect(text(best)).toContain('Clean Open Show')
    expect(text(best)).not.toContain('Jackpot Unfair Open')
    expect(text(best)).not.toContain('Jackpot Unfair Joined')

    const next = nextClipsSection()
    expect(next).toBeTruthy()
    expect(text(next)).toContain('Clean Joined Show')
    expect(text(next)).not.toContain('Jackpot Unfair Open')
    expect(text(next)).not.toContain('Jackpot Unfair Joined')

    // Person checks the Skipped filter: both unfair-rules campaigns sit with skipped campaigns
    const skippedChip = screen.getByRole('button', { name: /^Skipped 2$/i })
    await user.click(skippedChip)
    await settle(40)

    const unfairRow = findCampaignRow('Jackpot Unfair Open')
    const unfairRowText = text(unfairRow)

    expect(unfairRowText).toContain('Refuses clips under a set like rate')
    expect(unfairRowText).toContain('Refuses accounts with low engagement')
    expect(unfairRowText).toContain('Refuses clips if too few viewers are from certain countries')

    const workAnywayBtn = within(unfairRow).getByRole('button', { name: /^Work anyway$/i })
    expect(within(unfairRow).queryByRole('button', { name: /^Work on$/i })).toBeNull()

    // Person opens detail sheet to read why it is skipped and sees plain reasons + Work anyway
    const openTarget = unfairRow.querySelector('strong') ?? unfairRow
    await user.click(openTarget)
    await settle(40)
    const sheet = dialog()
    expect(sheet).toBeTruthy()
    const sheetText = text(sheet)
    expect(sheetText).toContain('Refuses clips under a set like rate')
    expect(sheetText).toContain('Refuses accounts with low engagement')
    expect(sheetText).toContain('Refuses clips if too few viewers are from certain countries')
    expect(within(sheet!).getByRole('button', { name: /^Work anyway$/i })).toBeTruthy()

    // Close detail sheet and press Work anyway on the row -> exact 1 campaign-set call
    await user.keyboard('{Escape}')
    await settle(30)
    await user.click(workAnywayBtn)
    await settle(60)

    const setCalls = fake.of('campaign-set')
    expect(setCalls).toHaveLength(1)
    expect(fake.flags(setCalls[0].args)).toEqual({
      id: 'clipster:u_open',
      action: 'work'
    })

    // Also verify Work anyway refusal shows bot error and sends exact single call
    fake.answers['campaign-set'] = () => ({
      ok: false,
      code: 'blocked',
      error: 'Cannot work on this campaign right now.'
    })
    const unfairJoinedRow = findCampaignRow('Jackpot Unfair Joined')
    await user.click(within(unfairJoinedRow).getByRole('button', { name: /^Work anyway$/i }))
    await settle(60)
    expect(fake.of('campaign-set')).toHaveLength(2)
    expect(fake.flags(fake.of('campaign-set')[1].args)).toEqual({
      id: 'vyro:u_join',
      action: 'work'
    })
    expect(text()).toContain('Cannot work on this campaign right now.')
  })
})

describe('UX99: Marketplace-off campaigns stay skipped, never suggested, and offer Turn on', () => {
  it('shows marketplace-off reason, blocks suggestions from off marketplaces even at highest payout, and turns marketplace back on from campaign row and detail sheet', async () => {
    const crBlocked = camp({
      id: 'cr_high',
      key: 'contentrewards:cr_high',
      title: 'Huge CR Blocked Show',
      source: 'contentrewards',
      status: 'joined',
      blocked: 'marketplace off: contentrewards'
    })
    const crUnblockedOffMarket = camp({
      id: 'cr_open',
      key: 'contentrewards:cr_open',
      title: 'Huge CR Unblocked Open',
      source: 'contentrewards',
      status: 'not_joined'
    })
    const clipClean = camp({
      id: 'clip_ok',
      key: 'clipster:clip_ok',
      title: 'Modest Clipster Show',
      source: 'clipster',
      status: 'joined'
    })
    const vyroOpen = camp({
      id: 'vyro_ok',
      key: 'vyro:vyro_ok',
      title: 'Modest Vyro Open',
      source: 'vyro',
      status: 'not_joined'
    })

    const ranking: ProfitRankingItem[] = [
      rankItem({ key: 'contentrewards:cr_high', id: 'cr_high', title: 'Huge CR Blocked Show', source: 'contentrewards', joined: true, usd_per_clip: 50.0, state: 'keep', rank: 1, reason: 'Top CR rate.' }),
      rankItem({ key: 'contentrewards:cr_open', id: 'cr_open', title: 'Huge CR Unblocked Open', source: 'contentrewards', joined: false, usd_per_clip: 40.0, state: 'keep', rank: 2, reason: 'Open CR rate.' }),
      // Even a ranking-only open campaign from an off marketplace must never be suggested
      rankItem({ key: 'contentrewards:cr_rank_only', id: 'cr_rank_only', title: 'Rank Only Off Market Show', source: 'contentrewards', joined: false, usd_per_clip: 60.0, state: 'keep', rank: 0, reason: 'Ranking only CR.' }),
      rankItem({ key: 'clipster:clip_ok', id: 'clip_ok', title: 'Modest Clipster Show', source: 'clipster', joined: true, usd_per_clip: 2.1, state: 'keep', rank: 3, reason: 'Steady Clipster.' }),
      rankItem({ key: 'vyro:vyro_ok', id: 'vyro_ok', title: 'Modest Vyro Open', source: 'vyro', joined: false, usd_per_clip: 1.8, state: 'keep', rank: 4, reason: 'Open Vyro.' })
    ]

    const { fake, user } = await openCampaigns(
      [crBlocked, crUnblockedOffMarket, clipClean, vyroOpen],
      ranking,
      { connections: defaultConnections(['clipster']) }
    )

    const best = bestToJoinSection()
    expect(best).toBeTruthy()
    expect(text(best)).toContain('Modest Vyro Open')
    expect(text(best)).not.toContain('Huge CR Blocked Show')
    expect(text(best)).not.toContain('Huge CR Unblocked Open')
    expect(text(best)).not.toContain('Rank Only Off Market Show')

    const next = nextClipsSection()
    expect(next).toBeTruthy()
    expect(text(next)).toContain('Modest Clipster Show')
    expect(text(next)).not.toContain('Huge CR Blocked Show')
    expect(text(next)).not.toContain('Huge CR Unblocked Open')

    // Person filters Skipped -> sees the marketplace-off campaign with plain reason and Turn on button
    await user.click(screen.getByRole('button', { name: /^Skipped 1$/i }))
    await settle(40)

    const crRow = findCampaignRow('Huge CR Blocked Show')
    expect(text(crRow)).toContain('New clips for Content Rewards are off')

    // Check detail sheet also shows reason and Turn on Content Rewards
    const openTarget = crRow.querySelector('strong') ?? crRow
    await user.click(openTarget)
    await settle(40)
    const sheet = dialog()
    expect(sheet).toBeTruthy()
    expect(text(sheet)).toContain('New clips for Content Rewards are off')
    expect(within(sheet!).getByRole('button', { name: /^Turn on Content Rewards$/i })).toBeTruthy()
    expect(within(sheet!).queryByRole('button', { name: /^Work on$/i })).toBeNull()
    expect(within(sheet!).queryByRole('button', { name: /^Work anyway$/i })).toBeNull()
    await user.keyboard('{Escape}')
    await settle(30)

    const turnOnBtn = within(crRow).getByRole('button', { name: /^Turn on Content Rewards$/i })
    expect(within(crRow).queryByRole('button', { name: /^Work on$/i })).toBeNull()
    expect(within(crRow).queryByRole('button', { name: /^Work anyway$/i })).toBeNull()

    // Person presses Turn on Content Rewards -> exact 1 marketplaces-set call and 0 campaign-set calls
    await user.click(turnOnBtn)
    await settle(60)

    expect(fake.of('campaign-set')).toHaveLength(0)
    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'contentrewards',
      'new-clips': 'true'
    })

    // Platforms count now includes Content Rewards (1/3) and switch is ON
    expect(screen.getByRole('button', { name: /^Platforms 1\/3$/i })).toBeTruthy()
    await ensurePlatformsPanelOpen(user)
    expect(marketSwitch('contentrewards').getAttribute('aria-checked')).toBe('true')
  })

  it('shows error alert and keeps marketplace off when Turn on from a campaign fails', async () => {
    const vyroBlocked = camp({
      id: 'v_off',
      key: 'vyro:v_off',
      title: 'Vyro Off Show',
      source: 'vyro',
      status: 'joined',
      blocked: 'marketplace off: vyro'
    })
    const ranking = [
      rankItem({ key: 'vyro:v_off', id: 'v_off', title: 'Vyro Off Show', source: 'vyro', joined: true, usd_per_clip: 15.0, rank: 1 })
    ]

    const { fake, user } = await openCampaigns([vyroBlocked], ranking, {
      connections: defaultConnections(['clipster']),
      marketplaces: [
        { name: 'clipster', new_clips: true },
        { name: 'vyro', new_clips: false },
        { name: 'contentrewards', new_clips: false }
      ],
      prepare: f => {
        f.answers['marketplaces-set'] = () => ({
          ok: false,
          code: 'write_failed',
          error: 'Could not enable Vyro.'
        })
      }
    })

    expect(bestToJoinSection()).toBeNull()
    expect(nextClipsSection()).toBeNull()

    await user.click(screen.getByRole('button', { name: /^Skipped 1$/i }))
    await settle(40)
    const row = findCampaignRow('Vyro Off Show')
    expect(text(row)).toContain('New clips for Vyro are off')

    await user.click(within(row).getByRole('button', { name: /^Turn on Vyro$/i }))
    await settle(60)

    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'vyro',
      'new-clips': 'true'
    })
    expect(screen.getByRole('button', { name: /^Platforms 1\/1$/i })).toBeTruthy()
    expect(text(screen.getByRole('alert'))).toContain('Could not enable Vyro.')
  })
})

describe('Seeded property tests (fast-check)', () => {
  it('UX97 property: shown switch states and Platforms N/M count equal the bot last accepted state after overlapping flips, random reply order, and random refusals', async () => {
    const marketArb = fc.constantFrom<MarketplaceName>('clipster', 'vyro', 'contentrewards')
    const outcomeArb = fc.constantFrom<'ok' | 'ok_override' | 'ok_false' | 'reject'>(
      'ok',
      'ok_override',
      'ok_false',
      'reject'
    )
    const opArb = fc.oneof(
      fc.record({ kind: fc.constant<'flip'>('flip'), market: marketArb, outcome: outcomeArb }),
      fc.record({ kind: fc.constant<'flip'>('flip'), market: marketArb, outcome: outcomeArb }),
      fc.record({ kind: fc.constant<'deliver'>('deliver'), pick: fc.nat(20) })
    )
    const scenarioArb = fc.record({
      initial: fc.record({
        clipster: fc.boolean(),
        vyro: fc.boolean(),
        contentrewards: fc.boolean()
      }),
      ops: fc.array(opArb, { minLength: 4, maxLength: 10 }),
      drainPicks: fc.array(fc.nat(20), { minLength: 6, maxLength: 6 })
    })

    await fc.assert(
      fc.asyncProperty(scenarioArb, async ({ initial, ops, drainPicks }) => {
        const botState: Record<MarketplaceName, boolean> = { ...initial }
        const linked: Record<MarketplaceName, boolean> = {
          clipster: true,
          vyro: true,
          contentrewards: false
        }
        interface PendingCall {
          market: MarketplaceName
          gate: ReturnType<typeof deferred<any>>
          outcome: 'ok' | 'ok_override' | 'ok_false' | 'reject'
          payload: any
        }
        const pending: PendingCall[] = []
        let nextOutcome: 'ok' | 'ok_override' | 'ok_false' | 'reject' = 'ok'

        try {
          const { fake, user } = await openCampaigns(
            [camp({ id: 'p1', key: 'clipster:p1', title: 'Prop Show' })],
            [rankItem({ key: 'clipster:p1', id: 'p1', title: 'Prop Show' })],
            {
              connections: defaultConnections(['clipster', 'vyro']),
              marketplaces: ALL_MARKETS.map(name => ({ name, new_clips: botState[name] })),
              prepare: f => {
                f.answers['marketplaces-get'] = () => ({
                  ok: true,
                  marketplaces: ALL_MARKETS.map(name => ({ name, new_clips: botState[name] }))
                })
                f.answers['marketplaces-set'] = (fl: Record<string, string>) => {
                  const name = fl.name as MarketplaceName
                  const wanted = fl['new-clips'] === 'true'
                  const outcome = nextOutcome
                  const gate = deferred<any>()
                  let payload: any
                  if (outcome === 'reject') {
                    payload = new Error(`Transport failed for ${name}`)
                  } else if (outcome === 'ok_false') {
                    payload = { ok: false, code: 'refused', error: `Refused ${name}` }
                  } else {
                    botState[name] = outcome === 'ok_override' ? !wanted : wanted
                    payload = {
                      ok: true,
                      marketplaces: ALL_MARKETS.map(m => ({ name: m, new_clips: botState[m] }))
                    }
                  }
                  pending.push({ market: name, gate, outcome, payload })
                  return gate.promise
                }
              }
            }
          )

          await ensurePlatformsPanelOpen(user)

          const assertMatchesBot = () => {
            for (const m of ALL_MARKETS) {
              expect(marketSwitch(m).disabled).toBe(false)
              expect(marketSwitch(m).getAttribute('aria-checked')).toBe(String(botState[m]))
            }
            const expectedOn = ALL_MARKETS.filter(m => botState[m]).length
            const expectedLinked = ALL_MARKETS.filter(m => botState[m] && linked[m]).length
            expect(
              screen.getByRole('button', { name: new RegExp(`^Platforms ${expectedLinked}/${expectedOn}$`, 'i') })
            ).toBeTruthy()
          }

          const deliverOne = async (pick: number) => {
            if (pending.length === 0) return
            const item = pending.splice(pick % pending.length, 1)[0]
            await act(async () => {
              if (item.outcome === 'reject') item.gate.reject(item.payload)
              else item.gate.resolve(item.payload)
            })
            await settle(35)
            if (pending.length === 0) assertMatchesBot()
          }

          let expectedCalls = 0
          for (const op of ops) {
            if (op.kind === 'flip') {
              const sw = marketSwitch(op.market)
              const alreadyInFlight = pending.some(x => x.market === op.market)
              if (alreadyInFlight) {
                expect(sw.disabled).toBe(true)
                await user.click(sw)
                await settle(10)
                expect(fake.of('marketplaces-set')).toHaveLength(expectedCalls)
              } else {
                const wanted = sw.getAttribute('aria-checked') !== 'true'
                nextOutcome = op.outcome
                await user.click(sw)
                await settle(15)
                expectedCalls += 1
                const calls = fake.of('marketplaces-set')
                expect(calls).toHaveLength(expectedCalls)
                expect(fake.flags(calls[expectedCalls - 1].args)).toEqual({
                  name: op.market,
                  'new-clips': String(wanted)
                })
              }
            } else {
              await deliverOne(op.pick)
            }
          }

          let drainIdx = 0
          while (pending.length > 0) {
            await deliverOne(drainPicks[drainIdx % drainPicks.length])
            drainIdx += 1
          }

          assertMatchesBot()
        } finally {
          cleanup()
        }
      }),
      { seed: 20261228, numRuns: 15 }
    )
  }, 60_000)

  it('UX98/UX99 property: no suggestion ever comes from a blocked campaign or an off marketplace', async () => {
    const blockedArb = fc.constantFrom<string | undefined>(
      undefined,
      undefined,
      undefined,
      undefined,
      'unfair rules: engagement_minimum',
      'unfair rules: low_engagement_ban, audience_demand',
      'marketplace off: contentrewards',
      'marketplace off: vyro',
      'marketplace off: clipster',
      'manual skip'
    )
    const campSpecArb = fc.record({
      source: fc.constantFrom<MarketplaceName>('clipster', 'vyro', 'contentrewards'),
      joined: fc.boolean(),
      usd: fc.integer({ min: 1, max: 60 }),
      blocked: blockedArb
    })
    const scenarioArb = fc.record({
      markets: fc.record({
        clipster: fc.boolean(),
        vyro: fc.boolean(),
        contentrewards: fc.boolean()
      }),
      specs: fc.array(campSpecArb, { minLength: 2, maxLength: 6 })
    })

    await fc.assert(
      fc.asyncProperty(scenarioArb, async ({ markets, specs }) => {
        const campaigns: RawCampaign[] = specs.map((s, idx) => {
          const id = `pc_${idx}`
          return camp({
            id,
            key: `${s.source}:${id}`,
            title: `PropCamp_${idx}_ZZ`,
            source: s.source,
            status: s.joined ? 'joined' : 'not_joined',
            blocked: s.blocked
          })
        })

        const rankedOrder = specs
          .map((s, idx) => ({ s, idx }))
          .sort((a, b) => b.s.usd - a.s.usd)

        const ranking: ProfitRankingItem[] = rankedOrder.map(({ s, idx }, rIdx) => {
          const id = `pc_${idx}`
          return rankItem({
            key: `${s.source}:${id}`,
            id,
            title: `PropCamp_${idx}_ZZ`,
            source: s.source,
            joined: s.joined,
            usd_per_clip: s.usd,
            state: 'keep',
            rank: rIdx + 1,
            reason: `Pays $${s.usd} per clip.`
          })
        })

        await openCampaigns(campaigns, ranking, {
          connections: defaultConnections(['clipster']),
          marketplaces: ALL_MARKETS.map(name => ({ name, new_clips: markets[name] }))
        })

        const shownSuggestions = suggestionTexts().join(' | ')
        for (let idx = 0; idx < specs.length; idx++) {
          const s = specs[idx]
          const isForbidden = Boolean(s.blocked && s.blocked.trim()) || !markets[s.source]
          if (isForbidden) {
            expect(shownSuggestions).not.toContain(`PropCamp_${idx}_ZZ`)
          }
        }
      }),
      { seed: 20261229, numRuns: 15 }
    )
  }, 60_000)
})

function statusReadCount(fake: any): number {
  return (
    fake.of('status').length +
    fake.other.filter((c: any) => c.cmd === 'desk_read').length
  )
}

describe('Post-save refresh, refused save isolation, and overlapping flips', () => {
  it('turning a marketplace ON via its switch re-reads ranking and status so its campaign becomes suggested and loses its off reason without manual refresh', async () => {
    let savedOn = false
    const crOpenBlocked = camp({
      id: 'cr_open',
      key: 'contentrewards:cr_open',
      title: 'CR Open Gem',
      source: 'contentrewards',
      status: 'not_joined',
      blocked: 'marketplace off: contentrewards'
    })
    const crJoinedBlocked = camp({
      id: 'cr_join',
      key: 'contentrewards:cr_join',
      title: 'CR Joined Gem',
      source: 'contentrewards',
      status: 'joined',
      blocked: 'marketplace off: contentrewards'
    })
    const clipOpen = camp({
      id: 'clip_open',
      key: 'clipster:clip_open',
      title: 'Modest Clipster Open',
      source: 'clipster',
      status: 'not_joined'
    })
    const clipJoined = camp({
      id: 'clip_join',
      key: 'clipster:clip_join',
      title: 'Modest Clipster Joined',
      source: 'clipster',
      status: 'joined'
    })

    const rankingBefore: ProfitRankingItem[] = [
      rankItem({ key: 'clipster:clip_open', id: 'clip_open', title: 'Modest Clipster Open', source: 'clipster', joined: false, usd_per_clip: 1.5, state: 'keep', rank: 1, reason: 'Before save open.' }),
      rankItem({ key: 'clipster:clip_join', id: 'clip_join', title: 'Modest Clipster Joined', source: 'clipster', joined: true, usd_per_clip: 1.2, state: 'keep', rank: 2, reason: 'Before save joined.' })
    ]
    const rankingAfter: ProfitRankingItem[] = [
      rankItem({ key: 'contentrewards:cr_open', id: 'cr_open', title: 'CR Open Gem', source: 'contentrewards', joined: false, usd_per_clip: 18.0, state: 'keep', rank: 1, reason: 'Freshly allowed CR open.' }),
      rankItem({ key: 'contentrewards:cr_join', id: 'cr_join', title: 'CR Joined Gem', source: 'contentrewards', joined: true, usd_per_clip: 16.0, state: 'keep', rank: 2, reason: 'Freshly allowed CR joined.' }),
      rankItem({ key: 'clipster:clip_open', id: 'clip_open', title: 'Modest Clipster Open', source: 'clipster', joined: false, usd_per_clip: 1.5, state: 'keep', rank: 3, reason: 'Before save open.' }),
      rankItem({ key: 'clipster:clip_join', id: 'clip_join', title: 'Modest Clipster Joined', source: 'clipster', joined: true, usd_per_clip: 1.2, state: 'keep', rank: 4, reason: 'Before save joined.' })
    ]

    const { fake, user, store } = await openCampaigns(
      [crOpenBlocked, crJoinedBlocked, clipOpen, clipJoined],
      rankingBefore,
      {
        connections: defaultConnections(['clipster']),
        prepare: f => {
          f.answers['profit-get'] = () => ({
            ok: true,
            enabled: true,
            profile: 'max',
            ranking: savedOn ? rankingAfter : rankingBefore
          })
          f.answers['marketplaces-set'] = (fl: Record<string, string>) => {
            const name = fl.name
            const nextVal = fl['new-clips'] === 'true'
            const hit = store.find(m => m.name === name)
            if (hit) hit.new_clips = nextVal
            if (name === 'contentrewards' && nextVal) {
              savedOn = true
              f.state.desk = makeBaseDesk({
                campaigns: [
                  { ...crOpenBlocked, blocked: undefined },
                  { ...crJoinedBlocked, blocked: undefined },
                  clipOpen,
                  clipJoined
                ],
                sources: { clipster: { live: 4 } }
              })
            }
            return { ok: true, marketplaces: store.map(m => ({ ...m })) }
          }
        }
      }
    )

    // Before flip: Clipster is suggested; CR campaigns are skipped with the off reason
    expect(text(bestToJoinSection())).toContain('Modest Clipster Open')
    expect(text(bestToJoinSection())).not.toContain('CR Open Gem')
    expect(text(nextClipsSection())).toContain('Modest Clipster Joined')
    expect(text(nextClipsSection())).not.toContain('CR Joined Gem')

    await user.click(screen.getByRole('button', { name: /^Skipped 2$/i }))
    await settle(40)
    expect(text(findCampaignRow('CR Joined Gem'))).toContain('New clips for Content Rewards are off')
    await user.click(screen.getByRole('button', { name: /^All 4$/i }))
    await settle(40)

    await ensurePlatformsPanelOpen(user)
    const profitBefore = fake.of('profit-get').length
    const statusBefore = statusReadCount(fake)

    // Flip Content Rewards switch ON without clicking any manual refresh
    await user.click(marketSwitch('contentrewards'))
    await settle(80)

    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'contentrewards',
      'new-clips': 'true'
    })
    // Page really re-read both ranking and status after the save
    expect(fake.of('profit-get').length).toBeGreaterThan(profitBefore)
    expect(statusReadCount(fake)).toBeGreaterThan(statusBefore)

    // Newly allowed CR campaigns are now suggested in both boxes and lost their off reason
    expect(text(bestToJoinSection())).toContain('CR Open Gem')
    expect(text(bestToJoinSection())).toContain('Freshly allowed CR open.')
    expect(text(nextClipsSection())).toContain('CR Joined Gem')
    expect(text(nextClipsSection())).toContain('Freshly allowed CR joined.')

    const crJoinedRow = findCampaignRow('CR Joined Gem')
    expect(text(crJoinedRow)).not.toContain('New clips for Content Rewards are off')
    expect(within(crJoinedRow).queryByRole('button', { name: /^Turn on Content Rewards$/i })).toBeNull()
    expect(within(crJoinedRow).getByRole('button', { name: /^Skip$/i })).toBeTruthy()
  })

  it('turning a marketplace ON via Turn on from a campaign row re-reads ranking and status without manual refresh', async () => {
    let savedOn = false
    const vyroOpenBlocked = camp({
      id: 'v_open',
      key: 'vyro:v_open',
      title: 'Vyro Row Open Star',
      source: 'vyro',
      status: 'not_joined',
      blocked: 'marketplace off: vyro'
    })
    const vyroJoinedBlocked = camp({
      id: 'v_join',
      key: 'vyro:v_join',
      title: 'Vyro Row Joined Star',
      source: 'vyro',
      status: 'joined',
      blocked: 'marketplace off: vyro'
    })
    const clipOpen = camp({
      id: 'c_open',
      key: 'clipster:c_open',
      title: 'Fallback Clipster Open',
      source: 'clipster',
      status: 'not_joined'
    })
    const clipJoined = camp({
      id: 'c_join',
      key: 'clipster:c_join',
      title: 'Fallback Clipster Joined',
      source: 'clipster',
      status: 'joined'
    })

    const rankingBefore: ProfitRankingItem[] = [
      rankItem({ key: 'clipster:c_open', id: 'c_open', title: 'Fallback Clipster Open', source: 'clipster', joined: false, usd_per_clip: 1.1, state: 'keep', rank: 1, reason: 'Fallback open.' }),
      rankItem({ key: 'clipster:c_join', id: 'c_join', title: 'Fallback Clipster Joined', source: 'clipster', joined: true, usd_per_clip: 1.0, state: 'keep', rank: 2, reason: 'Fallback joined.' })
    ]
    const rankingAfter: ProfitRankingItem[] = [
      rankItem({ key: 'vyro:v_open', id: 'v_open', title: 'Vyro Row Open Star', source: 'vyro', joined: false, usd_per_clip: 22.0, state: 'keep', rank: 1, reason: 'Fresh Vyro row open.' }),
      rankItem({ key: 'vyro:v_join', id: 'v_join', title: 'Vyro Row Joined Star', source: 'vyro', joined: true, usd_per_clip: 19.0, state: 'keep', rank: 2, reason: 'Fresh Vyro row joined.' }),
      rankItem({ key: 'clipster:c_open', id: 'c_open', title: 'Fallback Clipster Open', source: 'clipster', joined: false, usd_per_clip: 1.1, state: 'keep', rank: 3, reason: 'Fallback open.' }),
      rankItem({ key: 'clipster:c_join', id: 'c_join', title: 'Fallback Clipster Joined', source: 'clipster', joined: true, usd_per_clip: 1.0, state: 'keep', rank: 4, reason: 'Fallback joined.' })
    ]

    const { fake, user, store } = await openCampaigns(
      [vyroOpenBlocked, vyroJoinedBlocked, clipOpen, clipJoined],
      rankingBefore,
      {
        connections: defaultConnections(['clipster']),
        marketplaces: [
          { name: 'clipster', new_clips: true },
          { name: 'vyro', new_clips: false },
          { name: 'contentrewards', new_clips: false }
        ],
        prepare: f => {
          f.answers['profit-get'] = () => ({
            ok: true,
            enabled: true,
            profile: 'max',
            ranking: savedOn ? rankingAfter : rankingBefore
          })
          f.answers['marketplaces-set'] = (fl: Record<string, string>) => {
            const name = fl.name
            const nextVal = fl['new-clips'] === 'true'
            const hit = store.find(m => m.name === name)
            if (hit) hit.new_clips = nextVal
            if (name === 'vyro' && nextVal) {
              savedOn = true
              f.state.desk = makeBaseDesk({
                campaigns: [
                  { ...vyroOpenBlocked, blocked: undefined },
                  { ...vyroJoinedBlocked, blocked: undefined },
                  clipOpen,
                  clipJoined
                ],
                sources: { clipster: { live: 4 } }
              })
            }
            return { ok: true, marketplaces: store.map(m => ({ ...m })) }
          }
        }
      }
    )

    expect(text(bestToJoinSection())).toContain('Fallback Clipster Open')
    expect(text(nextClipsSection())).toContain('Fallback Clipster Joined')

    await user.click(screen.getByRole('button', { name: /^Skipped 2$/i }))
    await settle(40)
    const row = findCampaignRow('Vyro Row Joined Star')
    expect(text(row)).toContain('New clips for Vyro are off')

    const profitBefore = fake.of('profit-get').length
    const statusBefore = statusReadCount(fake)

    // Turn on Vyro from the campaign row
    await user.click(within(row).getByRole('button', { name: /^Turn on Vyro$/i }))
    await settle(80)

    expect(fake.of('campaign-set')).toHaveLength(0)
    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'vyro',
      'new-clips': 'true'
    })
    expect(fake.of('profit-get').length).toBeGreaterThan(profitBefore)
    expect(statusReadCount(fake)).toBeGreaterThan(statusBefore)

    // Both suggestions updated from re-read ranking & status
    expect(text(bestToJoinSection())).toContain('Vyro Row Open Star')
    expect(text(bestToJoinSection())).toContain('Fresh Vyro row open.')
    expect(text(nextClipsSection())).toContain('Vyro Row Joined Star')
    expect(text(nextClipsSection())).toContain('Fresh Vyro row joined.')

    // Campaign lost its off reason and moved out of Skipped
    await user.click(screen.getByRole('button', { name: /^All 4$/i }))
    await settle(40)
    const updatedRow = findCampaignRow('Vyro Row Joined Star')
    expect(text(updatedRow)).not.toContain('New clips for Vyro are off')
    expect(within(updatedRow).queryByRole('button', { name: /^Turn on Vyro$/i })).toBeNull()
  })

  it('turning a marketplace ON via Turn on from the detail sheet re-reads ranking and status without manual refresh', async () => {
    let savedOn = false
    const crOpenBlocked = camp({
      id: 'crs_open',
      key: 'contentrewards:crs_open',
      title: 'CR Sheet Open Star',
      source: 'contentrewards',
      status: 'not_joined',
      blocked: 'marketplace off: contentrewards'
    })
    const crJoinedBlocked = camp({
      id: 'crs_join',
      key: 'contentrewards:crs_join',
      title: 'CR Sheet Joined Star',
      source: 'contentrewards',
      status: 'joined',
      blocked: 'marketplace off: contentrewards'
    })
    const clipOpen = camp({
      id: 'cs_open',
      key: 'clipster:cs_open',
      title: 'Sheet Fallback Open',
      source: 'clipster',
      status: 'not_joined'
    })
    const clipJoined = camp({
      id: 'cs_join',
      key: 'clipster:cs_join',
      title: 'Sheet Fallback Joined',
      source: 'clipster',
      status: 'joined'
    })

    const rankingBefore: ProfitRankingItem[] = [
      rankItem({ key: 'clipster:cs_open', id: 'cs_open', title: 'Sheet Fallback Open', source: 'clipster', joined: false, usd_per_clip: 1.3, state: 'keep', rank: 1, reason: 'Old open.' }),
      rankItem({ key: 'clipster:cs_join', id: 'cs_join', title: 'Sheet Fallback Joined', source: 'clipster', joined: true, usd_per_clip: 1.1, state: 'keep', rank: 2, reason: 'Old joined.' })
    ]
    const rankingAfter: ProfitRankingItem[] = [
      rankItem({ key: 'contentrewards:crs_open', id: 'crs_open', title: 'CR Sheet Open Star', source: 'contentrewards', joined: false, usd_per_clip: 27.0, state: 'keep', rank: 1, reason: 'Fresh sheet CR open.' }),
      rankItem({ key: 'contentrewards:crs_join', id: 'crs_join', title: 'CR Sheet Joined Star', source: 'contentrewards', joined: true, usd_per_clip: 21.0, state: 'keep', rank: 2, reason: 'Fresh sheet CR joined.' }),
      rankItem({ key: 'clipster:cs_open', id: 'cs_open', title: 'Sheet Fallback Open', source: 'clipster', joined: false, usd_per_clip: 1.3, state: 'keep', rank: 3, reason: 'Old open.' }),
      rankItem({ key: 'clipster:cs_join', id: 'cs_join', title: 'Sheet Fallback Joined', source: 'clipster', joined: true, usd_per_clip: 1.1, state: 'keep', rank: 4, reason: 'Old joined.' })
    ]

    const { fake, user, store } = await openCampaigns(
      [crOpenBlocked, crJoinedBlocked, clipOpen, clipJoined],
      rankingBefore,
      {
        connections: defaultConnections(['clipster']),
        prepare: f => {
          f.answers['profit-get'] = () => ({
            ok: true,
            enabled: true,
            profile: 'max',
            ranking: savedOn ? rankingAfter : rankingBefore
          })
          f.answers['marketplaces-set'] = (fl: Record<string, string>) => {
            const name = fl.name
            const nextVal = fl['new-clips'] === 'true'
            const hit = store.find(m => m.name === name)
            if (hit) hit.new_clips = nextVal
            if (name === 'contentrewards' && nextVal) {
              savedOn = true
              f.state.desk = makeBaseDesk({
                campaigns: [
                  { ...crOpenBlocked, blocked: undefined },
                  { ...crJoinedBlocked, blocked: undefined },
                  clipOpen,
                  clipJoined
                ],
                sources: { clipster: { live: 4 } }
              })
            }
            return { ok: true, marketplaces: store.map(m => ({ ...m })) }
          }
        }
      }
    )

    await user.click(screen.getByRole('button', { name: /^Skipped 2$/i }))
    await settle(40)
    const row = findCampaignRow('CR Sheet Joined Star')
    await user.click(row.querySelector('strong') ?? row)
    await settle(40)

    const sheet = dialog()
    expect(sheet).toBeTruthy()
    expect(text(sheet)).toContain('New clips for Content Rewards are off')

    const profitBefore = fake.of('profit-get').length
    const statusBefore = statusReadCount(fake)

    // Turn on Content Rewards from inside the detail sheet
    await user.click(within(sheet!).getByRole('button', { name: /^Turn on Content Rewards$/i }))
    await settle(80)

    expect(fake.of('campaign-set')).toHaveLength(0)
    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'contentrewards',
      'new-clips': 'true'
    })
    expect(fake.of('profit-get').length).toBeGreaterThan(profitBefore)
    expect(statusReadCount(fake)).toBeGreaterThan(statusBefore)

    // Close detail sheet if still open and verify suggestions & cleared off reason
    if (dialog()) {
      expect(text(dialog())).not.toContain('New clips for Content Rewards are off')
      expect(within(dialog()!).queryByRole('button', { name: /^Turn on Content Rewards$/i })).toBeNull()
      await user.keyboard('{Escape}')
      await settle(30)
    }

    expect(text(bestToJoinSection())).toContain('CR Sheet Open Star')
    expect(text(bestToJoinSection())).toContain('Fresh sheet CR open.')
    expect(text(nextClipsSection())).toContain('CR Sheet Joined Star')
    expect(text(nextClipsSection())).toContain('Fresh sheet CR joined.')

    await user.click(screen.getByRole('button', { name: /^All 4$/i }))
    await settle(40)
    const updatedRow = findCampaignRow('CR Sheet Joined Star')
    expect(text(updatedRow)).not.toContain('New clips for Content Rewards are off')
    expect(within(updatedRow).queryByRole('button', { name: /^Turn on Content Rewards$/i })).toBeNull()
  })

  it('turning a marketplace OFF via its switch re-reads ranking and status, removes its campaigns from both suggestions, and shows the off reason without manual refresh', async () => {
    let savedOff = false
    const vyroOpen = camp({
      id: 'vo_1',
      key: 'vyro:vo_1',
      title: 'Vyro Top Open',
      source: 'vyro',
      status: 'not_joined'
    })
    const vyroJoined = camp({
      id: 'vj_1',
      key: 'vyro:vj_1',
      title: 'Vyro Top Joined',
      source: 'vyro',
      status: 'joined'
    })
    const clipOpen = camp({
      id: 'co_1',
      key: 'clipster:co_1',
      title: 'Clipster Next Open',
      source: 'clipster',
      status: 'not_joined'
    })
    const clipJoined = camp({
      id: 'cj_1',
      key: 'clipster:cj_1',
      title: 'Clipster Next Joined',
      source: 'clipster',
      status: 'joined'
    })

    // Before turning Vyro off, profit-get only returns Vyro at top (Clipster is only returned after re-read)
    const rankingBefore: ProfitRankingItem[] = [
      rankItem({ key: 'vyro:vo_1', id: 'vo_1', title: 'Vyro Top Open', source: 'vyro', joined: false, usd_per_clip: 24.0, state: 'keep', rank: 1, reason: 'Vyro open leader.' }),
      rankItem({ key: 'vyro:vj_1', id: 'vj_1', title: 'Vyro Top Joined', source: 'vyro', joined: true, usd_per_clip: 20.0, state: 'keep', rank: 2, reason: 'Vyro joined leader.' })
    ]
    const rankingAfter: ProfitRankingItem[] = [
      rankItem({ key: 'clipster:co_1', id: 'co_1', title: 'Clipster Next Open', source: 'clipster', joined: false, usd_per_clip: 3.5, state: 'keep', rank: 1, reason: 'Re-read Clipster open.' }),
      rankItem({ key: 'clipster:cj_1', id: 'cj_1', title: 'Clipster Next Joined', source: 'clipster', joined: true, usd_per_clip: 2.8, state: 'keep', rank: 2, reason: 'Re-read Clipster joined.' })
    ]

    const { fake, user, store } = await openCampaigns(
      [vyroOpen, vyroJoined, clipOpen, clipJoined],
      rankingBefore,
      {
        connections: defaultConnections(['clipster']),
        prepare: f => {
          f.answers['profit-get'] = () => ({
            ok: true,
            enabled: true,
            profile: 'max',
            ranking: savedOff ? rankingAfter : rankingBefore
          })
          f.answers['marketplaces-set'] = (fl: Record<string, string>) => {
            const name = fl.name
            const nextVal = fl['new-clips'] === 'true'
            const hit = store.find(m => m.name === name)
            if (hit) hit.new_clips = nextVal
            if (name === 'vyro' && !nextVal) {
              savedOff = true
              f.state.desk = makeBaseDesk({
                campaigns: [
                  { ...vyroOpen, blocked: 'marketplace off: vyro' },
                  { ...vyroJoined, blocked: 'marketplace off: vyro' },
                  clipOpen,
                  clipJoined
                ],
                sources: { clipster: { live: 4 } }
              })
            }
            return { ok: true, marketplaces: store.map(m => ({ ...m })) }
          }
        }
      }
    )

    // Before flip: Vyro leads both suggestions
    expect(text(bestToJoinSection())).toContain('Vyro Top Open')
    expect(text(nextClipsSection())).toContain('Vyro Top Joined')

    await ensurePlatformsPanelOpen(user)
    const profitBefore = fake.of('profit-get').length
    const statusBefore = statusReadCount(fake)

    // Turn Vyro OFF without manual refresh
    await user.click(marketSwitch('vyro'))
    await settle(80)

    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'vyro',
      'new-clips': 'false'
    })
    expect(fake.of('profit-get').length).toBeGreaterThan(profitBefore)
    expect(statusReadCount(fake)).toBeGreaterThan(statusBefore)

    // Vyro left both suggestions and newly re-read Clipster campaigns replaced them
    const bestText = text(bestToJoinSection())
    expect(bestText).not.toContain('Vyro Top Open')
    expect(bestText).not.toContain('Vyro Top Joined')
    expect(bestText).toContain('Clipster Next Open')
    expect(bestText).toContain('Re-read Clipster open.')

    const nextText = text(nextClipsSection())
    expect(nextText).not.toContain('Vyro Top Open')
    expect(nextText).not.toContain('Vyro Top Joined')
    expect(nextText).toContain('Clipster Next Joined')
    expect(nextText).toContain('Re-read Clipster joined.')

    // Vyro campaigns now appear in Skipped with the off reason and Turn on Vyro
    await user.click(screen.getByRole('button', { name: /^Skipped 2$/i }))
    await settle(40)
    const vyroRow = findCampaignRow('Vyro Top Joined')
    expect(text(vyroRow)).toContain('New clips for Vyro are off')
    expect(within(vyroRow).getByRole('button', { name: /^Turn on Vyro$/i })).toBeTruthy()
  })

  it('after a refused save (ok: false or rejected), does not re-read ranking or status as if it had worked', async () => {
    let attempted = false
    let mode: 'ok_false' | 'reject' = 'ok_false'
    const crBlocked = camp({
      id: 'cr_ref',
      key: 'contentrewards:cr_ref',
      title: 'Refused CR Show',
      source: 'contentrewards',
      status: 'joined',
      blocked: 'marketplace off: contentrewards'
    })
    const clipOpen = camp({
      id: 'c_stay',
      key: 'clipster:c_stay',
      title: 'Steady Clipster Open',
      source: 'clipster',
      status: 'not_joined'
    })

    const rankingInitial: ProfitRankingItem[] = [
      rankItem({ key: 'clipster:c_stay', id: 'c_stay', title: 'Steady Clipster Open', source: 'clipster', joined: false, usd_per_clip: 2.0, state: 'keep', rank: 1, reason: 'Steady open.' })
    ]
    const rankingPoison: ProfitRankingItem[] = [
      rankItem({ key: 'contentrewards:cr_ref', id: 'cr_ref', title: 'POISON_UNREAD_RANKING', source: 'contentrewards', joined: false, usd_per_clip: 99.0, state: 'keep', rank: 1, reason: 'Must never be read on refused save.' })
    ]

    const { fake, user } = await openCampaigns([crBlocked, clipOpen], rankingInitial, {
      connections: defaultConnections(['clipster']),
      prepare: f => {
        f.answers['profit-get'] = () => ({
          ok: true,
          enabled: true,
          profile: 'max',
          ranking: attempted ? rankingPoison : rankingInitial
        })
        f.answers['marketplaces-set'] = () => {
          attempted = true
          // Even if desk on disk would differ if re-read, a refused save must NOT re-read it
          f.state.desk = makeBaseDesk({
            campaigns: [
              { ...crBlocked, title: 'POISON_UNREAD_STATUS', blocked: undefined },
              clipOpen
            ],
            sources: { clipster: { live: 2 } }
          })
          if (mode === 'reject') {
            return Promise.reject(new Error('Bot pipe disconnected.'))
          }
          return { ok: false, code: 'write_failed', error: 'Refused marketplace write.' }
        }
      }
    })

    await ensurePlatformsPanelOpen(user)
    const profitBefore1 = fake.of('profit-get').length
    const statusBefore1 = statusReadCount(fake)

    // Subcase 1: switch flip returns ok: false
    await user.click(marketSwitch('contentrewards'))
    await settle(80)

    expect(fake.of('marketplaces-set')).toHaveLength(1)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'contentrewards',
      'new-clips': 'true'
    })
    expect(fake.of('profit-get')).toHaveLength(profitBefore1)
    expect(statusReadCount(fake)).toBe(statusBefore1)
    expect(marketSwitch('contentrewards').getAttribute('aria-checked')).toBe('false')
    expect(text(screen.getByRole('alert'))).toContain('Refused marketplace write.')
    expect(text()).not.toContain('POISON_UNREAD_RANKING')
    expect(text()).not.toContain('POISON_UNREAD_STATUS')

    // Subcase 2: Turn on from campaign row rejects
    mode = 'reject'
    await user.click(screen.getByRole('button', { name: /^Skipped 1$/i }))
    await settle(40)
    const row = findCampaignRow('Refused CR Show')
    const profitBefore2 = fake.of('profit-get').length
    const statusBefore2 = statusReadCount(fake)

    await user.click(within(row).getByRole('button', { name: /^Turn on Content Rewards$/i }))
    await settle(80)

    expect(fake.of('marketplaces-set')).toHaveLength(2)
    expect(fake.flags(fake.of('marketplaces-set')[1].args)).toEqual({
      name: 'contentrewards',
      'new-clips': 'true'
    })
    expect(fake.of('profit-get')).toHaveLength(profitBefore2)
    expect(statusReadCount(fake)).toBe(statusBefore2)
    expect(text()).not.toContain('POISON_UNREAD_RANKING')
    expect(text()).not.toContain('POISON_UNREAD_STATUS')
    expect(text(findCampaignRow('Refused CR Show'))).toContain('New clips for Content Rewards are off')
  })

  it('when two marketplaces are flipped one after the other while the first is still saving (in-order and mixed failure), both end in the state the bot last accepted', async () => {
    // Subcase A: both succeed in order while overlapping in flight
    const gateCR = deferred<any>()
    const gateVyro = deferred<any>()
    const { fake: fakeA, user: userA } = await openCampaigns(
      [camp({ id: 'ov1', key: 'clipster:ov1', title: 'Overlap Show A' })],
      [rankItem({ key: 'clipster:ov1', id: 'ov1', title: 'Overlap Show A' })],
      {
        connections: defaultConnections(['clipster']),
        prepare: f => {
          f.answers['marketplaces-set'] = (fl: Record<string, string>) => {
            if (fl.name === 'contentrewards') return gateCR.promise
            if (fl.name === 'vyro') return gateVyro.promise
            return { ok: true, marketplaces: freshMarketplaces() }
          }
        }
      }
    )

    await ensurePlatformsPanelOpen(userA)
    const crSwA = marketSwitch('contentrewards')
    const vyroSwA = marketSwitch('vyro')

    await userA.click(crSwA)
    await settle(15)
    expect(crSwA.disabled).toBe(true)
    expect(vyroSwA.disabled).toBe(false)

    await userA.click(vyroSwA)
    await settle(15)
    expect(vyroSwA.disabled).toBe(true)

    expect(fakeA.of('marketplaces-set')).toHaveLength(2)
    expect(fakeA.flags(fakeA.of('marketplaces-set')[0].args)).toEqual({
      name: 'contentrewards',
      'new-clips': 'true'
    })
    expect(fakeA.flags(fakeA.of('marketplaces-set')[1].args)).toEqual({
      name: 'vyro',
      'new-clips': 'false'
    })

    await act(async () => {
      gateCR.resolve({
        ok: true,
        marketplaces: [
          { name: 'clipster', new_clips: true },
          { name: 'vyro', new_clips: true },
          { name: 'contentrewards', new_clips: true }
        ]
      })
    })
    await settle(30)

    await act(async () => {
      gateVyro.resolve({
        ok: true,
        marketplaces: [
          { name: 'clipster', new_clips: true },
          { name: 'vyro', new_clips: false },
          { name: 'contentrewards', new_clips: true }
        ]
      })
    })
    await settle(60)

    expect(marketSwitch('clipster').getAttribute('aria-checked')).toBe('true')
    expect(marketSwitch('vyro').getAttribute('aria-checked')).toBe('false')
    expect(marketSwitch('contentrewards').getAttribute('aria-checked')).toBe('true')
    expect(screen.getByRole('button', { name: /^Platforms 1\/2$/i })).toBeTruthy()
    cleanup()

    // Subcase B: first save fails (ok: false) while second save succeeds (in-flight overlap)
    const gateFail = deferred<any>()
    const gateOk = deferred<any>()
    const { fake: fakeB, user: userB } = await openCampaigns(
      [camp({ id: 'ov2', key: 'clipster:ov2', title: 'Overlap Show B' })],
      [rankItem({ key: 'clipster:ov2', id: 'ov2', title: 'Overlap Show B' })],
      {
        connections: defaultConnections(['clipster']),
        prepare: f => {
          f.answers['marketplaces-set'] = (fl: Record<string, string>) => {
            if (fl.name === 'contentrewards') return gateFail.promise
            if (fl.name === 'vyro') return gateOk.promise
            return { ok: true, marketplaces: freshMarketplaces() }
          }
        }
      }
    )

    await ensurePlatformsPanelOpen(userB)
    await userB.click(marketSwitch('contentrewards'))
    await settle(15)
    await userB.click(marketSwitch('vyro'))
    await settle(15)

    expect(fakeB.of('marketplaces-set')).toHaveLength(2)

    // First succeeds (CR stays false because it fails AFTER Vyro succeeds), verifying revert does not touch Vyro
    await act(async () => {
      gateOk.resolve({
        ok: true,
        marketplaces: [
          { name: 'clipster', new_clips: true },
          { name: 'vyro', new_clips: false },
          { name: 'contentrewards', new_clips: true }
        ]
      })
    })
    await settle(30)
    await act(async () => {
      gateFail.resolve({ ok: false, code: 'write_failed', error: 'Content Rewards save refused.' })
    })
    await settle(60)

    expect(marketSwitch('clipster').getAttribute('aria-checked')).toBe('true')
    expect(marketSwitch('vyro').getAttribute('aria-checked')).toBe('false')
    expect(marketSwitch('contentrewards').getAttribute('aria-checked')).toBe('false')
    expect(screen.getByRole('button', { name: /^Platforms 1\/1$/i })).toBeTruthy()
  })

  it('when two marketplaces are flipped while the first is still saving and the second reply arrives first, the older reply does not overwrite the newer bot state', async () => {
    const gateCR = deferred<any>()
    const gateVyro = deferred<any>()
    const { fake, user } = await openCampaigns(
      [camp({ id: 'ov3', key: 'clipster:ov3', title: 'Overlap OutOfOrder Show' })],
      [rankItem({ key: 'clipster:ov3', id: 'ov3', title: 'Overlap OutOfOrder Show' })],
      {
        connections: defaultConnections(['clipster']),
        prepare: f => {
          f.answers['marketplaces-set'] = (fl: Record<string, string>) => {
            if (fl.name === 'contentrewards') return gateCR.promise
            if (fl.name === 'vyro') return gateVyro.promise
            return { ok: true, marketplaces: freshMarketplaces() }
          }
        }
      }
    )

    await ensurePlatformsPanelOpen(user)
    await user.click(marketSwitch('contentrewards'))
    await settle(15)
    await user.click(marketSwitch('vyro'))
    await settle(15)

    expect(fake.of('marketplaces-set')).toHaveLength(2)
    expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
      name: 'contentrewards',
      'new-clips': 'true'
    })
    expect(fake.flags(fake.of('marketplaces-set')[1].args)).toEqual({
      name: 'vyro',
      'new-clips': 'false'
    })

    // Second (newer) reply arrives first with final bot state: CR=true, Vyro=false
    await act(async () => {
      gateVyro.resolve({
        ok: true,
        marketplaces: [
          { name: 'clipster', new_clips: true },
          { name: 'vyro', new_clips: false },
          { name: 'contentrewards', new_clips: true }
        ]
      })
    })
    await settle(30)

    // First (older) reply arrives second with earlier snapshot: CR=true, Vyro=true
    await act(async () => {
      gateCR.resolve({
        ok: true,
        marketplaces: [
          { name: 'clipster', new_clips: true },
          { name: 'vyro', new_clips: true },
          { name: 'contentrewards', new_clips: true }
        ]
      })
    })
    await settle(60)

    expect(marketSwitch('clipster').getAttribute('aria-checked')).toBe('true')
    expect(marketSwitch('vyro').getAttribute('aria-checked')).toBe('false')
    expect(marketSwitch('contentrewards').getAttribute('aria-checked')).toBe('true')
    expect(screen.getByRole('button', { name: /^Platforms 1\/2$/i })).toBeTruthy()
  })
})

describe('Overlapping refusal matrix: A refused while B accepted across all start orders, answer orders, and directions', () => {
  type StartOrder = 'A_first' | 'B_first'
  type AnswerOrder = 'B_first' | 'A_first'
  type RefusalMode = 'ok_false' | 'throw'

  async function runOverlapRefusalMatrix(refusalMode: RefusalMode) {
    const startOrders: StartOrder[] = ['A_first', 'B_first']
    const answerOrders: AnswerOrder[] = ['B_first', 'A_first']
    const directionPairs: { initA: boolean; initB: boolean; label: string }[] = [
      { initA: false, initB: true, label: 'A off->on, B on->off' },
      { initA: true, initB: false, label: 'A on->off, B off->on' },
      { initA: true, initB: true, label: 'A on->off, B on->off' },
      { initA: false, initB: false, label: 'A off->on, B off->on' }
    ]

    for (const startOrder of startOrders) {
      for (const answerOrder of answerOrders) {
        for (const { initA, initB, label } of directionPairs) {
          const gateA = deferred<any>()
          const gateB = deferred<any>()
          const marketA: MarketplaceName = 'contentrewards'
          const marketB: MarketplaceName = 'vyro'
          const wantA = !initA
          const wantB = !initB

          try {
            const { fake, user } = await openCampaigns(
              [camp({ id: 'mx1', key: 'clipster:mx1', title: `Matrix ${refusalMode} ${label}` })],
              [rankItem({ key: 'clipster:mx1', id: 'mx1', title: `Matrix ${refusalMode} ${label}` })],
              {
                connections: defaultConnections(['clipster', 'vyro']),
                marketplaces: [
                  { name: 'clipster', new_clips: true },
                  { name: marketB, new_clips: initB },
                  { name: marketA, new_clips: initA }
                ],
                prepare: f => {
                  f.answers['marketplaces-set'] = (fl: Record<string, string>) => {
                    if (fl.name === marketA) return gateA.promise
                    if (fl.name === marketB) return gateB.promise
                    return { ok: true, marketplaces: freshMarketplaces() }
                  }
                }
              }
            )

            await ensurePlatformsPanelOpen(user)
            const swA = marketSwitch(marketA)
            const swB = marketSwitch(marketB)
            expect(swA.getAttribute('aria-checked')).toBe(String(initA))
            expect(swB.getAttribute('aria-checked')).toBe(String(initB))

            const firstMarket = startOrder === 'A_first' ? marketA : marketB
            const secondMarket = startOrder === 'A_first' ? marketB : marketA
            const firstWant = startOrder === 'A_first' ? wantA : wantB
            const secondWant = startOrder === 'A_first' ? wantB : wantA

            await user.click(marketSwitch(firstMarket))
            await settle(10)
            expect(marketSwitch(firstMarket).disabled).toBe(true)
            expect(marketSwitch(secondMarket).disabled).toBe(false)

            await user.click(marketSwitch(secondMarket))
            await settle(10)
            expect(marketSwitch(secondMarket).disabled).toBe(true)

            expect(fake.of('marketplaces-set')).toHaveLength(2)
            expect(fake.flags(fake.of('marketplaces-set')[0].args)).toEqual({
              name: firstMarket,
              'new-clips': String(firstWant)
            })
            expect(fake.flags(fake.of('marketplaces-set')[1].args)).toEqual({
              name: secondMarket,
              'new-clips': String(secondWant)
            })

            const deliverB = async () => {
              await act(async () => {
                gateB.resolve({
                  ok: true,
                  marketplaces: [
                    { name: 'clipster', new_clips: true },
                    { name: marketB, new_clips: wantB },
                    { name: marketA, new_clips: initA }
                  ]
                })
              })
              await settle(25)
            }

            const deliverA = async () => {
              await act(async () => {
                if (refusalMode === 'ok_false') {
                  gateA.resolve({
                    ok: false,
                    code: 'write_failed',
                    error: `Refused ${marketA} (${startOrder}/${answerOrder}/${label})`
                  })
                } else {
                  gateA.reject(new Error(`Thrown ${marketA} (${startOrder}/${answerOrder}/${label})`))
                }
              })
              await settle(25)
            }

            if (answerOrder === 'B_first') {
              await deliverB()
              await deliverA()
            } else {
              await deliverA()
              await deliverB()
            }
            await settle(35)

            expect(marketSwitch(marketA).disabled).toBe(false)
            expect(marketSwitch(marketB).disabled).toBe(false)
            expect(marketSwitch(marketA).getAttribute('aria-checked')).toBe(String(initA))
            expect(marketSwitch(marketB).getAttribute('aria-checked')).toBe(String(wantB))
            expect(marketSwitch('clipster').getAttribute('aria-checked')).toBe('true')

            const expectedOn = 1 + (wantB ? 1 : 0) + (initA ? 1 : 0)
            const expectedLinked = 1 + (wantB ? 1 : 0)
            expect(
              screen.getByRole('button', { name: new RegExp(`^Platforms ${expectedLinked}/${expectedOn}$`, 'i') })
            ).toBeTruthy()
            expect(screen.getByRole('alert')).toBeTruthy()
          } finally {
            cleanup()
          }
        }
      }
    }
  }

  it('when A is refused with ok: false while B is accepted, A reverts and B keeps its accepted state across all start orders, answer orders, and on/off directions', async () => {
    await runOverlapRefusalMatrix('ok_false')
  }, 60_000)

  it('when A fails with a thrown error while B is accepted, A reverts and B keeps its accepted state across all start orders, answer orders, and on/off directions', async () => {
    await runOverlapRefusalMatrix('throw')
  }, 60_000)
})

const UNFAIR_PLAIN: Record<string, string> = {
  engagement_minimum: 'Refuses clips under a set like rate',
  low_engagement_ban: 'Refuses accounts with low engagement',
  audience_demand: 'Refuses clips if too few viewers are from certain countries'
}

const ALL_UNFAIR_CODES = ['engagement_minimum', 'low_engagement_ban', 'audience_demand'] as const
type UnfairCode = (typeof ALL_UNFAIR_CODES)[number]

function joinParts(parts: string[], sep: ', ' | '; '): string {
  return parts.filter(Boolean).join(sep)
}

describe('UX98 & UX99 multi-source reasons: blocked, paused_why, gated_why, and per-account expected', () => {
  interface MultiSourceSpec {
    name: string
    campaign: Partial<RawCampaign>
    expected?: RawExpectedAccount[]
    wantTurnOn?: MarketplaceName
    wantWorkAnyway?: boolean
    wantPlain: string[]
  }

  async function verifyMultiSourceCase(spec: MultiSourceSpec) {
    const target = camp({
      id: 'ms_t',
      key: 'clipster:ms_t',
      title: 'MultiSource Target',
      source: 'clipster',
      status: 'not_joined',
      ...spec.campaign
    })
    const cleanOpen = camp({
      id: 'ms_clean_open',
      key: 'clipster:ms_clean_open',
      title: 'Clean Backup Open',
      source: 'clipster',
      status: 'not_joined'
    })
    const cleanJoined = camp({
      id: 'ms_clean_join',
      key: 'vyro:ms_clean_join',
      title: 'Clean Backup Joined',
      source: 'vyro',
      status: 'joined'
    })
    const ranking: ProfitRankingItem[] = [
      rankItem({ key: 'clipster:ms_t', id: 'ms_t', title: 'MultiSource Target', source: 'clipster', joined: false, usd_per_clip: 85.0, state: 'keep', rank: 1, reason: 'Huge rate.' }),
      rankItem({ key: 'clipster:ms_clean_open', id: 'ms_clean_open', title: 'Clean Backup Open', source: 'clipster', joined: false, usd_per_clip: 1.5, state: 'keep', rank: 2, reason: 'Backup open.' }),
      rankItem({ key: 'vyro:ms_clean_join', id: 'ms_clean_join', title: 'Clean Backup Joined', source: 'vyro', joined: true, usd_per_clip: 1.2, state: 'keep', rank: 3, reason: 'Backup joined.' })
    ]

    const { user } = await openCampaigns([target, cleanOpen, cleanJoined], ranking, {
      connections: defaultConnections(['clipster', 'vyro']),
      // Keep all 3 marketplaces ON so detection must come from the campaign's reason fields
      marketplaces: [
        { name: 'clipster', new_clips: true },
        { name: 'vyro', new_clips: true },
        { name: 'contentrewards', new_clips: true }
      ],
      accounts: [
        { id: 'acc1', platform: 'youtube', handle: 'YT One' },
        { id: 'acc2', platform: 'tiktok', handle: 'TT Two' }
      ],
      expected: spec.expected ?? []
    })

    // Never suggested despite highest payout ($85/clip, rank 1)
    const shownSuggestions = suggestionTexts().join(' | ')
    expect(shownSuggestions, spec.name).not.toContain('MultiSource Target')

    // Sits in Skipped
    await user.click(screen.getByRole('button', { name: /^Skipped 1$/i }))
    await settle(35)
    const row = findCampaignRow('MultiSource Target')
    const rowText = text(row)

    for (const plain of spec.wantPlain) {
      expect(rowText, `${spec.name} (row plain reason)`).toContain(plain)
    }
    if (spec.wantTurnOn) {
      const btnName = new RegExp(`^Turn on ${DISPLAY_LABEL[spec.wantTurnOn]}$`, 'i')
      expect(within(row).getByRole('button', { name: btnName }), `${spec.name} (row Turn on)`).toBeTruthy()
      expect(within(row).queryByRole('button', { name: /^Work anyway$/i }), `${spec.name} (row no Work anyway)`).toBeNull()
      expect(within(row).queryByRole('button', { name: /^Work on$/i }), `${spec.name} (row no Work on)`).toBeNull()
    } else if (spec.wantWorkAnyway) {
      expect(within(row).getByRole('button', { name: /^Work anyway$/i }), `${spec.name} (row Work anyway)`).toBeTruthy()
      expect(within(row).queryByRole('button', { name: /^Work on$/i }), `${spec.name} (row no Work on)`).toBeNull()
    }

    // Open detail sheet and assert plain reasons + exact action button there too
    await user.click(row.querySelector('strong') ?? row)
    await settle(35)
    const sheet = dialog()
    expect(sheet, `${spec.name} (detail sheet)`).toBeTruthy()
    const sheetText = text(sheet)
    for (const plain of spec.wantPlain) {
      expect(sheetText, `${spec.name} (sheet plain reason)`).toContain(plain)
    }
    if (spec.wantTurnOn) {
      const btnName = new RegExp(`^Turn on ${DISPLAY_LABEL[spec.wantTurnOn]}$`, 'i')
      expect(within(sheet!).getByRole('button', { name: btnName }), `${spec.name} (sheet Turn on)`).toBeTruthy()
      expect(within(sheet!).queryByRole('button', { name: /^Work anyway$/i }), `${spec.name} (sheet no Work anyway)`).toBeNull()
      expect(within(sheet!).queryByRole('button', { name: /^Work on$/i }), `${spec.name} (sheet no Work on)`).toBeNull()
    } else if (spec.wantWorkAnyway) {
      expect(within(sheet!).getByRole('button', { name: /^Work anyway$/i }), `${spec.name} (sheet Work anyway)`).toBeTruthy()
      expect(within(sheet!).queryByRole('button', { name: /^Work on$/i }), `${spec.name} (sheet no Work on)`).toBeNull()
    }
  }

  it('from paused_why alone: unfair rules shows plain reason and Work anyway in row and detail sheet', async () => {
    await verifyMultiSourceCase({
      name: 'paused_why alone unfair rules',
      campaign: { paused: true, paused_why: 'unfair rules: low_engagement_ban' },
      wantWorkAnyway: true,
      wantPlain: [UNFAIR_PLAIN.low_engagement_ban]
    })
  })

  it('from paused_why alone: marketplace off shows plain reason and Turn on in row and detail sheet', async () => {
    await verifyMultiSourceCase({
      name: 'paused_why alone marketplace off',
      campaign: { paused: true, paused_why: 'marketplace off: vyro' },
      wantTurnOn: 'vyro',
      wantPlain: ['New clips for Vyro are off']
    })
  })

  it('from gated_why alone: unfair rules shows plain reason and Work anyway in row and detail sheet', async () => {
    await verifyMultiSourceCase({
      name: 'gated_why alone unfair rules',
      campaign: { status: 'gated', gated_why: 'unfair rules: engagement_minimum, low_engagement_ban' },
      wantWorkAnyway: true,
      wantPlain: [UNFAIR_PLAIN.engagement_minimum, UNFAIR_PLAIN.low_engagement_ban]
    })
  })

  it('from gated_why alone: marketplace off shows plain reason and Turn on in row and detail sheet', async () => {
    await verifyMultiSourceCase({
      name: 'gated_why alone marketplace off',
      campaign: { status: 'gated', gated_why: 'marketplace off: clipster' },
      wantTurnOn: 'clipster',
      wantPlain: ['New clips for Clipster are off']
    })
  })

  it('from per-account expected alone: unfair rules shows plain reason and Work anyway in row and detail sheet', async () => {
    await verifyMultiSourceCase({
      name: 'per-account expected alone unfair rules',
      campaign: { blocked: undefined },
      expected: [
        { account: 'acc1', platform: 'youtube', campaigns: [{ campaign: 'ms_t', title: 'MultiSource Target', blocked: 'unfair rules: engagement_minimum' }] },
        { account: 'acc2', platform: 'tiktok', campaigns: [{ campaign: 'ms_t', title: 'MultiSource Target', blocked: 'unfair rules: engagement_minimum' }] }
      ],
      wantWorkAnyway: true,
      wantPlain: [UNFAIR_PLAIN.engagement_minimum]
    })
  })

  it('from per-account expected alone: marketplace off shows plain reason and Turn on in row and detail sheet', async () => {
    await verifyMultiSourceCase({
      name: 'per-account expected alone marketplace off',
      campaign: { blocked: undefined },
      expected: [
        { account: 'acc1', platform: 'youtube', campaigns: [{ campaign: 'ms_t', title: 'MultiSource Target', blocked: 'marketplace off: vyro' }] },
        { account: 'acc2', platform: 'tiktok', campaigns: [{ campaign: 'ms_t', title: 'MultiSource Target', blocked: 'marketplace off: vyro' }] }
      ],
      wantTurnOn: 'vyro',
      wantPlain: ['New clips for Vyro are off']
    })
  })

  it('from per-account expected with different reasons per account: acc1 other + acc2 unfair rules shows plain reason and Work anyway', async () => {
    await verifyMultiSourceCase({
      name: 'per-account expected different reasons (other + unfair rules)',
      campaign: { blocked: undefined },
      expected: [
        { account: 'acc1', platform: 'youtube', campaigns: [{ campaign: 'ms_t', title: 'MultiSource Target', blocked: 'too_small' }] },
        { account: 'acc2', platform: 'tiktok', campaigns: [{ campaign: 'ms_t', title: 'MultiSource Target', blocked: 'unfair rules: audience_demand' }] }
      ],
      wantWorkAnyway: true,
      wantPlain: [UNFAIR_PLAIN.audience_demand]
    })
  })

  it('from per-account expected with different reasons per account: acc1 marketplace off + acc2 unfair rules shows both reasons and Turn on', async () => {
    await verifyMultiSourceCase({
      name: 'per-account expected different reasons (marketplace off + unfair rules)',
      campaign: { blocked: undefined },
      expected: [
        { account: 'acc1', platform: 'youtube', campaigns: [{ campaign: 'ms_t', title: 'MultiSource Target', blocked: 'marketplace off: contentrewards' }] },
        { account: 'acc2', platform: 'tiktok', campaigns: [{ campaign: 'ms_t', title: 'MultiSource Target', blocked: 'unfair rules: engagement_minimum' }] }
      ],
      wantTurnOn: 'contentrewards',
      wantPlain: ['New clips for Content Rewards are off', UNFAIR_PLAIN.engagement_minimum]
    })
  })

  it('both together across different places: paused_why marketplace off + blocked unfair rules shows both reasons and Turn on', async () => {
    await verifyMultiSourceCase({
      name: 'paused_why marketplace off + blocked unfair rules',
      campaign: {
        paused: true,
        paused_why: 'marketplace off: vyro',
        blocked: 'unfair rules: engagement_minimum, low_engagement_ban'
      },
      wantTurnOn: 'vyro',
      wantPlain: ['New clips for Vyro are off', UNFAIR_PLAIN.engagement_minimum, UNFAIR_PLAIN.low_engagement_ban]
    })
  })

  it('combined in one field with other reasons before and after unfair rules shows plain reasons and Work anyway', async () => {
    await verifyMultiSourceCase({
      name: 'blocked with other reasons before and after unfair rules',
      campaign: { blocked: 'no_footage; unfair rules: engagement_minimum, audience_demand; min_views' },
      wantWorkAnyway: true,
      wantPlain: [UNFAIR_PLAIN.engagement_minimum, UNFAIR_PLAIN.audience_demand]
    })
  })

  it('combined in one field with other reasons before marketplace off shows plain reason and Turn on', async () => {
    await verifyMultiSourceCase({
      name: 'blocked with other reasons before marketplace off',
      campaign: { blocked: 'no_footage; marketplace off: contentrewards; paused' },
      wantTurnOn: 'contentrewards',
      wantPlain: ['New clips for Content Rewards are off']
    })
  })

  it('both together in one field in reverse order (unfair rules then marketplace off) shows both reasons and Turn on', async () => {
    await verifyMultiSourceCase({
      name: 'blocked unfair rules then marketplace off',
      campaign: { blocked: 'unfair rules: low_engagement_ban; marketplace off: contentrewards' },
      wantTurnOn: 'contentrewards',
      wantPlain: ['New clips for Content Rewards are off', UNFAIR_PLAIN.low_engagement_ban]
    })
  })

  it('UX98/UX99 multi-source property: generated combinations across blocked, paused_why, gated_why, and per-account expected always show the right reasons and action in row and detail sheet and never suggest the campaign', async () => {
    const marketArb = fc.constantFrom<MarketplaceName>('clipster', 'vyro', 'contentrewards')
    const unfairSubsetArb = fc.subarray([...ALL_UNFAIR_CODES], { minLength: 1, maxLength: 3 })
    const otherReasonArb = fc.constantFrom('no_footage', 'manual skip', 'too_small', 'budget_low')
    const sepArb = fc.constantFrom<', ' | '; '>(', ', '; ')

    type Token =
      | { kind: 'other'; text: string }
      | { kind: 'unfair'; codes: UnfairCode[] }
      | { kind: 'off'; market: MarketplaceName }

    const tokenArb: fc.Arbitrary<Token> = fc.oneof(
      otherReasonArb.map(t => ({ kind: 'other' as const, text: t })),
      unfairSubsetArb.map(codes => ({ kind: 'unfair' as const, codes })),
      marketArb.map(market => ({ kind: 'off' as const, market }))
    )

    const slotArb = fc.record({
      active: fc.boolean(),
      tokens: fc.array(tokenArb, { minLength: 1, maxLength: 3 }),
      sep: sepArb
    })

    const scenarioArb = fc
      .record({
        joined: fc.boolean(),
        source: marketArb,
        offMarket: marketArb,
        blockedSlot: slotArb,
        pausedSlot: slotArb,
        gatedSlot: slotArb,
        useExpected: fc.boolean(),
        acc1Slot: fc.record({ tokens: fc.array(tokenArb, { minLength: 1, maxLength: 2 }), sep: sepArb }),
        acc2Slot: fc.record({ tokens: fc.array(tokenArb, { minLength: 1, maxLength: 2 }), sep: sepArb })
      })
      .filter(sc => {
        const activeTokens: Token[] = [
          ...(sc.blockedSlot.active ? sc.blockedSlot.tokens : []),
          ...(sc.pausedSlot.active ? sc.pausedSlot.tokens : []),
          ...(sc.gatedSlot.active ? sc.gatedSlot.tokens : []),
          ...(sc.useExpected ? [...sc.acc1Slot.tokens, ...sc.acc2Slot.tokens] : [])
        ]
        return activeTokens.some(t => t.kind === 'unfair' || t.kind === 'off')
      })

    const renderTokens = (tokens: Token[], offMarket: MarketplaceName, sep: ', ' | '; ') =>
      joinParts(
        tokens.map(t => {
          if (t.kind === 'other') return t.text
          if (t.kind === 'unfair') return `unfair rules: ${t.codes.join(', ')}`
          return `marketplace off: ${offMarket}`
        }),
        sep
      )

    await fc.assert(
      fc.asyncProperty(scenarioArb, async sc => {
        const activeTokens: Token[] = [
          ...(sc.blockedSlot.active ? sc.blockedSlot.tokens : []),
          ...(sc.pausedSlot.active ? sc.pausedSlot.tokens : []),
          ...(sc.gatedSlot.active ? sc.gatedSlot.tokens : []),
          ...(sc.useExpected ? [...sc.acc1Slot.tokens, ...sc.acc2Slot.tokens] : [])
        ]
        const hasOff = activeTokens.some(t => t.kind === 'off')
        const unfairCodes = new Set<UnfairCode>()
        for (const t of activeTokens) {
          if (t.kind === 'unfair') t.codes.forEach(c => unfairCodes.add(c))
        }

        const targetStatus = sc.gatedSlot.active ? 'gated' : sc.joined ? 'joined' : 'not_joined'
        const target = camp({
          id: 'mp_target',
          key: `${sc.source}:mp_target`,
          title: 'MultiProp_Target_ZZ',
          source: sc.source,
          status: targetStatus,
          blocked: sc.blockedSlot.active ? renderTokens(sc.blockedSlot.tokens, sc.offMarket, sc.blockedSlot.sep) : undefined,
          paused: sc.pausedSlot.active,
          paused_why: sc.pausedSlot.active ? renderTokens(sc.pausedSlot.tokens, sc.offMarket, sc.pausedSlot.sep) : undefined,
          gated_why: sc.gatedSlot.active ? renderTokens(sc.gatedSlot.tokens, sc.offMarket, sc.gatedSlot.sep) : undefined
        })

        const expectedRows: RawExpectedAccount[] = sc.useExpected
          ? [
              {
                account: 'acc1',
                platform: 'youtube',
                campaigns: [
                  {
                    campaign: 'mp_target',
                    title: 'MultiProp_Target_ZZ',
                    blocked: renderTokens(sc.acc1Slot.tokens, sc.offMarket, sc.acc1Slot.sep)
                  }
                ]
              },
              {
                account: 'acc2',
                platform: 'tiktok',
                campaigns: [
                  {
                    campaign: 'mp_target',
                    title: 'MultiProp_Target_ZZ',
                    blocked: renderTokens(sc.acc2Slot.tokens, sc.offMarket, sc.acc2Slot.sep)
                  }
                ]
              }
            ]
          : []

        const cleanOpen = camp({
          id: 'mp_clean_open',
          key: 'clipster:mp_clean_open',
          title: 'MultiProp_Clean_Open',
          source: 'clipster',
          status: 'not_joined'
        })
        const cleanJoined = camp({
          id: 'mp_clean_join',
          key: 'vyro:mp_clean_join',
          title: 'MultiProp_Clean_Joined',
          source: 'vyro',
          status: 'joined'
        })

        const ranking: ProfitRankingItem[] = [
          rankItem({
            key: `${sc.source}:mp_target`,
            id: 'mp_target',
            title: 'MultiProp_Target_ZZ',
            source: sc.source,
            joined: sc.joined,
            usd_per_clip: 90.0,
            state: 'keep',
            rank: 1,
            reason: 'Highest expected payout.'
          }),
          rankItem({
            key: 'clipster:mp_clean_open',
            id: 'mp_clean_open',
            title: 'MultiProp_Clean_Open',
            source: 'clipster',
            joined: false,
            usd_per_clip: 1.4,
            state: 'keep',
            rank: 2,
            reason: 'Clean open.'
          }),
          rankItem({
            key: 'vyro:mp_clean_join',
            id: 'mp_clean_join',
            title: 'MultiProp_Clean_Joined',
            source: 'vyro',
            joined: true,
            usd_per_clip: 1.1,
            state: 'keep',
            rank: 3,
            reason: 'Clean joined.'
          })
        ]

        try {
          const { user } = await openCampaigns([target, cleanOpen, cleanJoined], ranking, {
            connections: defaultConnections(['clipster', 'vyro']),
            marketplaces: [
              { name: 'clipster', new_clips: true },
              { name: 'vyro', new_clips: true },
              { name: 'contentrewards', new_clips: true }
            ],
            accounts: [
              { id: 'acc1', platform: 'youtube', handle: 'YT One' },
              { id: 'acc2', platform: 'tiktok', handle: 'TT Two' }
            ],
            expected: expectedRows
          })

          // Never suggested in Best open campaign to join or Next clips go to
          const shownSuggestions = suggestionTexts().join(' | ')
          expect(shownSuggestions).not.toContain('MultiProp_Target_ZZ')

          // Sits in Skipped
          await user.click(screen.getByRole('button', { name: /^Skipped 1$/i }))
          await settle(30)
          const row = findCampaignRow('MultiProp_Target_ZZ')
          const rowText = text(row)

          if (hasOff) {
            expect(rowText).toContain(`New clips for ${DISPLAY_LABEL[sc.offMarket]} are off`)
            expect(
              within(row).getByRole('button', { name: new RegExp(`^Turn on ${DISPLAY_LABEL[sc.offMarket]}$`, 'i') })
            ).toBeTruthy()
            expect(within(row).queryByRole('button', { name: /^Work anyway$/i })).toBeNull()
            expect(within(row).queryByRole('button', { name: /^Work on$/i })).toBeNull()
          } else {
            expect(within(row).getByRole('button', { name: /^Work anyway$/i })).toBeTruthy()
            expect(within(row).queryByRole('button', { name: /^Work on$/i })).toBeNull()
          }
          for (const code of unfairCodes) {
            expect(rowText).toContain(UNFAIR_PLAIN[code])
          }

          // Detail sheet must agree on plain reasons and action button
          await user.click(row.querySelector('strong') ?? row)
          await settle(30)
          const sheet = dialog()
          expect(sheet).toBeTruthy()
          const sheetText = text(sheet)
          if (hasOff) {
            expect(sheetText).toContain(`New clips for ${DISPLAY_LABEL[sc.offMarket]} are off`)
            expect(
              within(sheet!).getByRole('button', { name: new RegExp(`^Turn on ${DISPLAY_LABEL[sc.offMarket]}$`, 'i') })
            ).toBeTruthy()
            expect(within(sheet!).queryByRole('button', { name: /^Work anyway$/i })).toBeNull()
            expect(within(sheet!).queryByRole('button', { name: /^Work on$/i })).toBeNull()
          } else {
            expect(within(sheet!).getByRole('button', { name: /^Work anyway$/i })).toBeTruthy()
            expect(within(sheet!).queryByRole('button', { name: /^Work on$/i })).toBeNull()
          }
          for (const code of unfairCodes) {
            expect(sheetText).toContain(UNFAIR_PLAIN[code])
          }
        } finally {
          cleanup()
        }
      }),
      { seed: 20261230, numRuns: 18 }
    )
  }, 60_000)
})
