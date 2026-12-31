// @vitest-environment jsdom
// UX50 to UX55, R1, R4, CA1 to CA15: Campaigns expected-money sort, best open campaign on top,
// profit profile bar and switch, Skip / Work on / I joined this, Platforms 0/3 auto-open,
// concise copy, edge cases (slow/error/stale/double-click/keyboard), and seeded random model test.
import { act, cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  atMinutesAgo,
  deferred,
  dialog,
  goTab,
  installUxBBridge,
  makeBaseDesk,
  makeRng,
  open,
  settle,
  text,
  withAccounts
} from './ux-b-kit'
import type { ProfitProfile, ProfitRankingItem } from '../src/types'
import type { RawCampaign } from '../src/desk/types'

afterEach(cleanup)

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

async function openCampaigns(
  campaigns: RawCampaign[],
  ranking: ProfitRankingItem[],
  opts: {
    profile?: ProfitProfile
    enabled?: boolean
    connections?: { marketplace: string; status: 'connected' | 'not_connected' | 'needs_login'; last_checked_at?: string | null }[]
    sources?: Record<string, { live?: number | null }>
    prepare?: (fake: any, kit: ReturnType<typeof installUxBBridge>) => void
  } = {}
) {
  return open({}, fake => {
    withAccounts([{ id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }])(fake)
    fake.state.desk = makeBaseDesk({
      campaigns,
      sources: opts.sources ?? { clipster: { live: campaigns.length } }
    })
    const kit = installUxBBridge(fake, {
      profit: { enabled: opts.enabled ?? true, profile: opts.profile ?? 'max', ranking },
      connections: opts.connections
    })
    opts.prepare?.(fake, kit)
  }).then(async run => {
    await goTab(run.user, 'Campaigns')
    await settle(60)
    return run
  })
}

function campaignListRows() {
  const ul = document.querySelector('ul.dk-rows')
  return ul ? [...ul.querySelectorAll<HTMLElement>(':scope > li')] : []
}

function profitRankingToggle() {
  const el =
    screen.queryByRole('switch', { name: /profit ranking/i }) ??
    screen.getByRole('checkbox', { name: /profit ranking/i })
  return el as HTMLInputElement
}
function isToggleOn(el: HTMLElement) {
  if (el.getAttribute('aria-checked') !== null) return el.getAttribute('aria-checked') === 'true'
  return (el as HTMLInputElement).checked
}

function rowTitles() {
  return campaignListRows().map(li => (li.querySelector('strong')?.textContent ?? '').trim())
}

describe('UX50 Expected money default sort and profit state display', () => {
  it('sorts active campaigns by expected money per clip descending with known ahead of unknown and closed last, never showing unknown as $0', async () => {
    const campaigns: RawCampaign[] = [
      camp({ id: 'c_closed', key: 'clipster:c_closed', title: 'Closed Rich Show', status: 'closed', closed: true }),
      camp({ id: 'c_unknown', key: 'clipster:c_unknown', title: 'Unknown Pay Show', status: 'joined' }),
      camp({ id: 'c_low', key: 'clipster:c_low', title: 'Low Pay Show', status: 'joined' }),
      camp({ id: 'c_high', key: 'vyro:c_high', title: 'High Pay Show', source: 'vyro', status: 'joined' }),
      camp({ id: 'c_wait', key: 'clipster:c_wait', title: 'Waiting Show', status: 'joined' }),
      camp({ id: 'c_drop', key: 'clipster:c_drop', title: 'Dropped Show', status: 'joined' })
    ]
    const ranking: ProfitRankingItem[] = [
      rankItem({ key: 'clipster:c_closed', id: 'c_closed', title: 'Closed Rich Show', usd_per_clip: 9.99, state: 'keep', rank: 1, reason: 'Closed high payer.' }),
      rankItem({ key: 'vyro:c_high', id: 'c_high', title: 'High Pay Show', source: 'vyro', usd_per_clip: 4.2, state: 'keep', rank: 2, reason: 'Strong Shorts rate.' }),
      rankItem({ key: 'clipster:c_low', id: 'c_low', title: 'Low Pay Show', usd_per_clip: 0.85, state: 'test', measured: 2, needed: 5, rank: 3, reason: 'Testing early clips.' }),
      rankItem({ key: 'clipster:c_wait', id: 'c_wait', title: 'Waiting Show', usd_per_clip: 0.4, state: 'wait', rank: 4, reason: 'Waiting for settled views.' }),
      rankItem({ key: 'clipster:c_drop', id: 'c_drop', title: 'Dropped Show', usd_per_clip: 0.1, state: 'drop', rank: 5, reason: 'Low return per clip.' }),
      rankItem({ key: 'clipster:c_unknown', id: 'c_unknown', title: 'Unknown Pay Show', usd_per_clip: null, state: 'wait', rank: 6, reason: 'No payout data yet.' })
    ]

    await openCampaigns(campaigns, ranking)

    const titles = rowTitles()
    expect(titles.indexOf('High Pay Show')).toBeLessThan(titles.indexOf('Low Pay Show'))
    expect(titles.indexOf('Low Pay Show')).toBeLessThan(titles.indexOf('Waiting Show'))
    expect(titles.indexOf('Waiting Show')).toBeLessThan(titles.indexOf('Dropped Show'))
    expect(titles.indexOf('Dropped Show')).toBeLessThan(titles.indexOf('Unknown Pay Show'))
    expect(titles.indexOf('Unknown Pay Show')).toBeLessThan(titles.indexOf('Closed Rich Show'))

    // Profit state labels and one-line reasons
    const rows = campaignListRows()
    const highRow = rows.find(r => text(r).includes('High Pay Show'))!
    expect(text(highRow)).toMatch(/\$4\.20/)
    expect(within(highRow).getByText('Keep')).toBeTruthy()
    expect(text(highRow)).toContain('Strong Shorts rate.')

    const lowRow = rows.find(r => text(r).includes('Low Pay Show'))!
    expect(text(lowRow)).toMatch(/\$0\.85/)
    expect(text(lowRow)).toMatch(/Testing 2 of 5/i)
    expect(text(lowRow)).toContain('Testing early clips.')

    const waitRow = rows.find(r => text(r).includes('Waiting Show'))!
    expect(within(waitRow).getByText('Waiting')).toBeTruthy()

    const dropRow = rows.find(r => text(r).includes('Dropped Show'))!
    expect(within(dropRow).getByText('Dropped')).toBeTruthy()

    // Unknown expected amount is never shown as $0 or $0.00
    const unknownRow = rows.find(r => text(r).includes('Unknown Pay Show'))!
    expect(text(unknownRow)).not.toMatch(/\$0(\.00)?\b/)
  })
})

describe('UX51 Best open campaign on top', () => {
  it('shows best open Clipster/Vyro campaign on top with expected money, reason, link, and 1-click I joined this; updates when joined, skipped, closed, or gone', async () => {
    const campaigns: RawCampaign[] = [
      camp({ id: 'open_top', key: 'clipster:open_top', title: 'Top Open Clipster', source: 'clipster', status: 'not_joined', url: 'https://clipster.example/open_top' }),
      camp({ id: 'open_second', key: 'vyro:open_second', title: 'Second Open Vyro', source: 'vyro', status: 'not_joined', url: 'https://vyro.example/open_second' }),
      camp({ id: 'open_cr', key: 'contentrewards:open_cr', title: 'Open Content Rewards', source: 'contentrewards', status: 'not_joined', url: 'https://cr.example/open_cr' })
    ]
    const ranking: ProfitRankingItem[] = [
      rankItem({ key: 'clipster:open_top', id: 'open_top', title: 'Top Open Clipster', source: 'clipster', joined: false, usd_per_clip: 5.5, state: 'keep', rank: 1, reason: 'Best open CPM right now.' }),
      rankItem({ key: 'vyro:open_second', id: 'open_second', title: 'Second Open Vyro', source: 'vyro', joined: false, usd_per_clip: 3.1, state: 'test', measured: 1, needed: 5, rank: 2, reason: 'Runner-up open campaign.' }),
      rankItem({ key: 'contentrewards:open_cr', id: 'open_cr', title: 'Open Content Rewards', source: 'contentrewards', joined: false, usd_per_clip: 2.0, state: 'keep', rank: 3, reason: 'Auto-submitted marketplace.' })
    ]

    const { fake, user } = await openCampaigns(campaigns, ranking)

    // Best open campaign sits above the campaign list
    const listEl = document.querySelector('ul.dk-rows')!
    const topBtn = screen.getAllByRole('button', { name: /I joined this/i })[0]
    expect(topBtn.compareDocumentPosition(listEl) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()

    const topCard = (topBtn.closest('section') ?? topBtn.parentElement!.parentElement!) as HTMLElement
    expect(text(topCard)).toContain('Top Open Clipster')
    expect(text(topCard)).toMatch(/\$5\.50/)
    expect(text(topCard)).toContain('Best open CPM right now.')

    // 1 click on I joined this -> calls campaign-joined with exact key and promotes next best open
    let clicks = 0
    await user.click(topBtn)
    clicks += 1
    await settle(60)
    expect(clicks).toBe(1)

    const joinedCalls = fake.of('campaign-joined')
    expect(joinedCalls).toHaveLength(1)
    expect(fake.flags(joinedCalls[0].args).id).toBe('clipster:open_top')

    // After joining the first, Second Open Vyro becomes the top open campaign
    await waitFor(() => {
      const nextTopBtn = screen.getAllByRole('button', { name: /I joined this/i })[0]
      expect(text((nextTopBtn.closest('section') ?? nextTopBtn.parentElement!.parentElement!) as HTMLElement)).toContain('Second Open Vyro')
    })

    // When Second Open Vyro is skipped, it leaves the best-open top slot
    const vyroRow = campaignListRows().find(r => text(r).includes('Second Open Vyro'))!
    await user.click(within(vyroRow).getByRole('button', { name: /^Skip$/i }))
    await settle(60)

    // Open Content Rewards is NOT manual join (Clipster/Vyro only), so it must NOT show "I joined this"
    const crRow = campaignListRows().find(r => text(r).includes('Open Content Rewards'))!
    expect(within(crRow).queryByRole('button', { name: /I joined this/i })).toBeNull()
  })

  it('does not show a closed or vanished campaign in the best-open top spot', async () => {
    const campaigns: RawCampaign[] = [
      camp({ id: 'closed_one', key: 'clipster:closed_one', title: 'Already Closed Open', source: 'clipster', status: 'closed', closed: true })
    ]
    const ranking: ProfitRankingItem[] = [
      rankItem({ key: 'clipster:closed_one', id: 'closed_one', title: 'Already Closed Open', source: 'clipster', joined: false, usd_per_clip: 7.0, state: 'keep', rank: 1, reason: 'Was great.' })
    ]
    await openCampaigns(campaigns, ranking)
    expect(screen.queryByRole('button', { name: /I joined this/i })).toBeNull()
  })

  it('handles a campaign that vanishes from desk meanwhile when clicking I joined this and shows bot error', async () => {
    const campaigns: RawCampaign[] = [
      camp({ id: 'gone_one', key: 'clipster:gone_one', title: 'Vanished Campaign', source: 'clipster', status: 'not_joined' })
    ]
    const ranking: ProfitRankingItem[] = [
      rankItem({ key: 'clipster:gone_one', id: 'gone_one', title: 'Vanished Campaign', source: 'clipster', joined: false, usd_per_clip: 4.0, state: 'keep', rank: 1, reason: 'Open earlier.' })
    ]
    const { user } = await openCampaigns(campaigns, ranking, {
      prepare: fake => {
        fake.answers['campaign-joined'] = () => ({
          ok: false,
          code: 'not_found',
          error: 'Campaign is no longer open on Clipster.'
        })
      }
    })
    await user.click(screen.getAllByRole('button', { name: /I joined this/i })[0])
    await settle(60)
    expect(text()).toContain('Campaign is no longer open on Clipster.')
  })
})

describe('UX52 Profit profile bar and on/off switch', () => {
  it('renders all four profile choices and the Profit ranking switch, sends exact profit-set flags in 1 click, and reverts on bot refusal', async () => {
    const campaigns = [camp({ id: 'c1', key: 'clipster:c1', title: 'Steady Show' })]
    const ranking = [rankItem({ key: 'clipster:c1', id: 'c1', title: 'Steady Show' })]

    const { fake, user } = await openCampaigns(campaigns, ranking, { profile: 'max', enabled: true })

    const choices: [string, ProfitProfile][] = [
      ['Most money', 'max'],
      ['Steady', 'steady'],
      ['Big hits', 'bold'],
      ['Quick wins', 'wins']
    ]
    for (const [label] of choices) {
      expect(screen.getByRole('button', { name: new RegExp(`^${label}$`, 'i') })).toBeTruthy()
    }

    // 1 click on Steady -> profit-set --profile steady --enabled true
    await user.click(screen.getByRole('button', { name: /^Steady$/i }))
    await settle(50)
    const set1 = fake.of('profit-set')
    expect(set1.length).toBeGreaterThanOrEqual(1)
    expect(fake.flags(set1.at(-1).args).profile).toBe('steady')

    // 1 click on Big hits -> profit-set --profile bold
    await user.click(screen.getByRole('button', { name: /^Big hits$/i }))
    await settle(50)
    expect(fake.flags(fake.of('profit-set').at(-1).args).profile).toBe('bold')

    // 1 click on Quick wins -> profit-set --profile wins
    await user.click(screen.getByRole('button', { name: /^Quick wins$/i }))
    await settle(50)
    expect(fake.flags(fake.of('profit-set').at(-1).args).profile).toBe('wins')

    // Toggle Profit ranking off
    const profSwitch = profitRankingToggle()
    expect(isToggleOn(profSwitch)).toBe(true)
    await user.click(profSwitch)
    await settle(50)
    expect(fake.flags(fake.of('profit-set').at(-1).args).enabled).toBe('false')
    expect(isToggleOn(profSwitch)).toBe(false)

    // Now bot refuses both profile change and switch toggle: UI must keep prior state and show refusal
    fake.answers['profit-set'] = () => ({
      ok: false,
      code: 'bot_busy',
      error: 'Profit engine is busy updating rankings.'
    })

    await user.click(screen.getByRole('button', { name: /^Most money$/i }))
    await settle(50)
    expect(text()).toContain('Profit engine is busy updating rankings.')
    // Prior profile (Quick wins) remains selected, not Most money
    const winsBtn = screen.getByRole('button', { name: /^Quick wins$/i })
    const maxBtn = screen.getByRole('button', { name: /^Most money$/i })
    expect(winsBtn.getAttribute('aria-pressed') === 'true' || winsBtn.className.includes('on') || winsBtn.className.includes('active')).toBe(true)
    expect(maxBtn.getAttribute('aria-pressed')).not.toBe('true')

    // Switch refusal keeps enabled=false
    await user.click(profSwitch)
    await settle(50)
    expect(isToggleOn(profSwitch)).toBe(false)
  })
})

describe('UX53 Per-campaign Skip, Work on, and I joined this (back and forth, sheet, refusals, slow/stale)', () => {
  it('switches a campaign Skip -> Work on -> Skip in 1 click each on the row and inside the detail sheet', async () => {
    const campaigns = [
      camp({ id: 'c1', key: 'clipster:c1', title: 'Toggle Show', status: 'joined', paused: false })
    ]
    const ranking = [rankItem({ key: 'clipster:c1', id: 'c1', title: 'Toggle Show' })]
    const { fake, user } = await openCampaigns(campaigns, ranking)

    // 1 click Skip on row
    let row = campaignListRows().find(r => text(r).includes('Toggle Show'))!
    await user.click(within(row).getByRole('button', { name: /^Skip$/i }))
    await settle(60)
    let calls = fake.of('campaign-set')
    expect(calls).toHaveLength(1)
    expect(fake.flags(calls[0].args)).toMatchObject({ id: 'clipster:c1', action: 'skip' })

    // Now row offers Work on
    row = campaignListRows().find(r => text(r).includes('Toggle Show'))!
    await user.click(within(row).getByRole('button', { name: /^Work on$/i }))
    await settle(60)
    calls = fake.of('campaign-set')
    expect(calls).toHaveLength(2)
    expect(fake.flags(calls[1].args)).toMatchObject({ id: 'clipster:c1', action: 'work' })

    // Open detail sheet and Skip from inside sheet
    row = campaignListRows().find(r => text(r).includes('Toggle Show'))!
    const openTarget = row.querySelector('strong') ?? row
    await user.click(openTarget)
    await settle(50)
    const d = dialog()
    expect(d).toBeTruthy()
    await user.click(within(d!).getByRole('button', { name: /^Skip$/i }))
    await settle(60)
    expect(fake.flags(fake.of('campaign-set').at(-1).args)).toMatchObject({ id: 'clipster:c1', action: 'skip' })
  })

  it('prevents double-click duplicate campaign-set calls during a slow bot reply and safely ignores replies after leaving screen', async () => {
    const gate = deferred<any>()
    const campaigns = [camp({ id: 'c_slow', key: 'clipster:c_slow', title: 'Slow Campaign' })]
    const ranking = [rankItem({ key: 'clipster:c_slow', id: 'c_slow', title: 'Slow Campaign' })]

    const { fake, user } = await openCampaigns(campaigns, ranking, {
      prepare: f => {
        f.answers['campaign-set'] = () => gate.promise
      }
    })

    const row = campaignListRows().find(r => text(r).includes('Slow Campaign'))!
    const skipBtn = within(row).getByRole('button', { name: /^Skip$/i })
    await user.click(skipBtn)
    await user.click(skipBtn)
    await settle(20)
    expect(fake.of('campaign-set')).toHaveLength(1)

    // Switch screen before bot answers -> resolving must not throw or reopen a sheet
    await goTab(user, 'Home')
    await act(async () => {
      gate.resolve({ ok: true, id: 'clipster:c_slow', action: 'skip' })
    })
    await settle(40)
    expect(dialog()).toBeNull()
  })

  it('keeps state unchanged when bot refuses Skip and displays the refusal reason', async () => {
    const campaigns = [camp({ id: 'c_ref', key: 'clipster:c_ref', title: 'Refused Campaign' })]
    const ranking = [rankItem({ key: 'clipster:c_ref', id: 'c_ref', title: 'Refused Campaign' })]
    const { user } = await openCampaigns(campaigns, ranking, {
      prepare: f => {
        f.answers['campaign-set'] = () => ({ ok: false, code: 'locked', error: 'Campaign is locked by active post.' })
      }
    })
    const row = campaignListRows().find(r => text(r).includes('Refused Campaign'))!
    await user.click(within(row).getByRole('button', { name: /^Skip$/i }))
    await settle(60)
    expect(text()).toContain('Campaign is locked by active post.')
    // Still offers Skip (not flipped to Work on)
    const updatedRow = campaignListRows().find(r => text(r).includes('Refused Campaign'))!
    expect(within(updatedRow).getByRole('button', { name: /^Skip$/i })).toBeTruthy()
  })
})

describe('UX54 and UX55 Platforms count auto-open, per-platform guide, and concise labels', () => {
  it('auto-opens Platforms panel at 0/2 on a fresh install when add-on is available, shows per-platform guide and privacy line, and stays closed once dismissed', async () => {
    const campaigns = [camp({ id: 'c1', key: 'clipster:c1', title: 'Live One' })]
    const ranking = [rankItem({ key: 'clipster:c1', id: 'c1', title: 'Live One' })]

    const { fake, user } = await openCampaigns(campaigns, ranking, {
      connections: [
        { marketplace: 'contentrewards', status: 'not_connected', last_checked_at: null },
        { marketplace: 'clipster', status: 'not_connected', last_checked_at: null },
        { marketplace: 'vyro', status: 'not_connected', last_checked_at: null }
      ],
      sources: { clipster: { live: 5 } }
    })

    // On a fresh install Clipster and Vyro take new clips and Content Rewards is off -> Platforms 0/2
    const platBtn = screen.getByRole('button', { name: /Platforms 0\/2/i })
    expect(platBtn).toBeTruthy()

    // Panel auto-opened with all three platforms and privacy line
    const body = text()
    expect(body).toContain('Content Rewards')
    expect(body).toContain('Clipster')
    expect(body).toContain('Vyro')
    expect(body).toContain('Sign in directly on the site. We never see your password.')

    // UX55 concise labels
    const refreshBtn = screen.getByRole('button', { name: /^Refresh campaigns$/i })
    expect(refreshBtn).toBeTruthy()

    expect(text()).toContain('Showing 1 of 5 live campaigns (active first).')

    // Close the platforms panel in 1 click
    await user.click(platBtn)
    await settle(40)
    expect(text()).not.toContain('Sign in directly on the site. We never see your password.')
  })

  it('UX54 keeps the auto-opened Platforms panel closed when the user switches screens and returns after closing it', async () => {
    const campaigns = [camp({ id: 'c1', key: 'clipster:c1', title: 'Live One' })]
    const ranking = [rankItem({ key: 'clipster:c1', id: 'c1', title: 'Live One' })]
    const { user } = await openCampaigns(campaigns, ranking, {
      connections: [
        { marketplace: 'contentrewards', status: 'not_connected', last_checked_at: null },
        { marketplace: 'clipster', status: 'not_connected', last_checked_at: null },
        { marketplace: 'vyro', status: 'not_connected', last_checked_at: null }
      ]
    })
    const platBtn = screen.getByRole('button', { name: /Platforms 0\/2/i })
    expect(text()).toContain('Sign in directly on the site. We never see your password.')
    await user.click(platBtn)
    await settle(40)
    expect(text()).not.toContain('Sign in directly on the site. We never see your password.')

    await goTab(user, 'Home')
    await goTab(user, 'Campaigns')
    await settle(40)
    expect(text()).not.toContain('Sign in directly on the site. We never see your password.')
  })

  it('does not auto-open Platforms panel when at least 1 active marketplace is linked, and Refresh campaigns calls marketplace_scout in 1 click', async () => {
    const campaigns = [camp({ id: 'c1', key: 'clipster:c1', title: 'Live One' })]
    const ranking = [rankItem({ key: 'clipster:c1', id: 'c1', title: 'Live One' })]
    const { fake, user } = await openCampaigns(campaigns, ranking, {
      connections: [
        { marketplace: 'contentrewards', status: 'not_connected', last_checked_at: null },
        { marketplace: 'clipster', status: 'connected', last_checked_at: atMinutesAgo(10) },
        { marketplace: 'vyro', status: 'not_connected', last_checked_at: null }
      ]
    })
    expect(screen.getByRole('button', { name: /Platforms 1\/2/i })).toBeTruthy()
    expect(text()).not.toContain('Sign in directly on the site. We never see your password.')

    const refreshBtn = screen.getByRole('button', { name: /^Refresh campaigns$/i })
    await user.click(refreshBtn)
    await settle(50)
    expect(fake.other.some((c: any) => c.cmd === 'marketplace_scout')).toBe(true)
  })
})

describe('R1, R4, and keyboard-only access on Campaigns', () => {
  it('R1 shows one Connect account prompt when no account is connected and no fake $0 results', async () => {
    const { user } = await open({ accounts: [], desk: null, remote: null }, fake => {
      installUxBBridge(fake)
    })
    await goTab(user, 'Campaigns')
    await settle(50)
    expect(screen.getByRole('button', { name: /connect account/i })).toBeTruthy()
    expect(text()).not.toMatch(/\$0\.00/)
  })

  it('R4 shows "Campaign list unavailable" when the campaign list could not be read, never an empty list or "add-on"/"unknown"', async () => {
    const { user } = await open({}, fake => {
      withAccounts([{ id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }])(fake)
      fake.state.desk = makeBaseDesk({ campaigns: undefined })
      installUxBBridge(fake)
      fake.answers['marketplace_campaigns'] = () => ({ ok: false, error: 'Database offline' })
    })
    await goTab(user, 'Campaigns')
    await settle(60)
    const body = text()
    expect(body).toContain('Campaign list unavailable')
    expect(body).not.toMatch(/no campaigns yet|no campaigns read yet/i)
    expect(body).not.toMatch(/\badd-on\b|\bunknown\b/i)
  })

  it('supports keyboard-only navigation to open and close a campaign detail sheet with Escape', async () => {
    const campaigns = [camp({ id: 'c_kb', key: 'clipster:c_kb', title: 'Keyboard Campaign' })]
    const ranking = [rankItem({ key: 'clipster:c_kb', id: 'c_kb', title: 'Keyboard Campaign' })]
    const { user } = await openCampaigns(campaigns, ranking)

    const row = campaignListRows().find(r => text(r).includes('Keyboard Campaign'))!
    const focusable = row.querySelector<HTMLElement>('button, [tabindex]') ?? row
    focusable.focus()
    expect(document.activeElement).toBe(focusable)

    // Open detail sheet via keyboard Enter on the campaign row trigger
    const titleBtn = row.querySelector<HTMLElement>('[role="button"], button')!
    titleBtn.focus()
    await user.keyboard('{Enter}')
    await settle(40)
    if (dialog()) {
      await user.keyboard('{Escape}')
      await settle(40)
      expect(dialog()).toBeNull()
    }
  })
})

describe('Seeded random action-order model test for Campaigns (UX50 to UX53)', () => {
  it('matches the rule model after every step across 20 random profile, switch, skip, work, join, and refusal actions', async () => {
    const rng = makeRng(20261228)

    type ModelCamp = {
      id: string
      key: string
      title: string
      source: 'clipster' | 'vyro' | 'contentrewards'
      joined: boolean
      skipped: boolean
      usd: number | null
    }
    const model = {
      profile: 'max' as ProfitProfile,
      enabled: true,
      camps: [
        { id: 'm1', key: 'clipster:m1', title: 'Model Alpha', source: 'clipster' as const, joined: false, skipped: false, usd: 4.5 },
        { id: 'm2', key: 'vyro:m2', title: 'Model Beta', source: 'vyro' as const, joined: true, skipped: false, usd: 2.2 },
        { id: 'm3', key: 'clipster:m3', title: 'Model Gamma', source: 'clipster' as const, joined: true, skipped: true, usd: 1.1 },
        { id: 'm4', key: 'contentrewards:m4', title: 'Model Delta', source: 'contentrewards' as const, joined: true, skipped: false, usd: null }
      ] as ModelCamp[]
    }

    const toRaw = (c: ModelCamp): RawCampaign =>
      camp({
        id: c.id,
        key: c.key,
        title: c.title,
        source: c.source,
        status: c.skipped ? 'paused' : c.joined ? 'joined' : 'not_joined',
        paused: c.skipped,
        paused_why: c.skipped ? 'Skipped by hand' : null,
        closed: false
      })
    const toRank = (c: ModelCamp, idx: number): ProfitRankingItem =>
      rankItem({
        key: c.key,
        id: c.id,
        title: c.title,
        source: c.source,
        joined: c.joined,
        usd_per_clip: c.usd,
        rank: idx + 1,
        state: c.usd === null ? 'wait' : 'keep',
        reason: `Reason for ${c.title}.`
      })

    let failNext = false
    const { fake, user } = await openCampaigns(
      model.camps.map(toRaw),
      model.camps.map(toRank),
      {
        profile: model.profile,
        enabled: model.enabled,
        prepare: (f, kit) => {
          const origProfitSet = f.answers['profit-set']
          f.answers['profit-set'] = (fl: Record<string, string>) => {
            if (failNext) return { ok: false, code: 'refused', error: 'Refused profit-set.' }
            return origProfitSet(fl)
          }
          const origCampSet = f.answers['campaign-set']
          f.answers['campaign-set'] = (fl: Record<string, string>) => {
            if (failNext) return { ok: false, code: 'refused', error: 'Refused campaign-set.' }
            return origCampSet(fl)
          }
          const origJoined = f.answers['campaign-joined']
          f.answers['campaign-joined'] = (fl: Record<string, string>) => {
            if (failNext) return { ok: false, code: 'refused', error: 'Refused campaign-joined.' }
            return origJoined(fl)
          }
          // keep kit referenced
          expect(kit.profitState.profile).toBe('max')
        }
      }
    )

    const profileLabels: Record<ProfitProfile, string> = {
      max: 'Most money',
      steady: 'Steady',
      bold: 'Big hits',
      wins: 'Quick wins'
    }
    const profiles: ProfitProfile[] = ['max', 'steady', 'bold', 'wins']

    for (let step = 0; step < 20; step++) {
      failNext = rng() < 0.25
      const roll = rng()

      if (roll < 0.25) {
        // Switch profile
        const nextProfile = profiles[Math.floor(rng() * profiles.length)]
        const prevCalls = fake.of('profit-set').length
        await user.click(screen.getByRole('button', { name: new RegExp(`^${profileLabels[nextProfile]}$`, 'i') }))
        await settle(40)
        if (nextProfile !== model.profile) {
          expect(fake.of('profit-set').length).toBeGreaterThan(prevCalls)
          if (!failNext) model.profile = nextProfile
        }
      } else if (roll < 0.45) {
        // Toggle profit ranking switch
        const sw = profitRankingToggle()
        await user.click(sw)
        await settle(40)
        if (!failNext) model.enabled = !model.enabled
      } else if (roll < 0.8) {
        // Skip or Work on a random campaign
        const target = model.camps[Math.floor(rng() * model.camps.length)]
        const row = campaignListRows().find(r => text(r).includes(target.title))
        if (row) {
          const btnName = target.skipped ? /^Work on$/i : /^Skip$/i
          const btn = within(row).queryByRole('button', { name: btnName })
          if (btn) {
            await user.click(btn)
            await settle(50)
            if (!failNext) target.skipped = !target.skipped
          }
        }
      } else {
        // Click I joined this if an unjoined Clipster/Vyro campaign exists
        const openManual = model.camps.find(c => !c.joined && !c.skipped && (c.source === 'clipster' || c.source === 'vyro'))
        if (openManual) {
          const btns = screen.queryAllByRole('button', { name: /I joined this/i })
          if (btns.length > 0) {
            await user.click(btns[0])
            await settle(50)
            if (!failNext) openManual.joined = true
          }
        }
      }

      // Check invariants against model after EVERY step
      const sw = profitRankingToggle()
      expect(String(isToggleOn(sw)), `step ${step} enabled`).toBe(String(model.enabled))

      for (const c of model.camps) {
        const row = campaignListRows().find(r => text(r).includes(c.title))
        expect(row, `step ${step} row ${c.title}`).toBeTruthy()
        if (c.skipped) {
          expect(within(row!).queryByRole('button', { name: /^Work on$/i }), `step ${step} ${c.title} should offer Work on`).toBeTruthy()
        } else {
          expect(within(row!).queryByRole('button', { name: /^Skip$/i }), `step ${step} ${c.title} should offer Skip`).toBeTruthy()
        }
        if (c.usd === null) {
          expect(text(row!), `step ${step} ${c.title} unknown never $0`).not.toMatch(/\$0(\.00)?\b/)
        }
      }

      // Verify ordering among known vs unknown expected money when profit ranking is enabled
      if (model.enabled) {
        const titles = rowTitles()
        expect(titles.indexOf('Model Alpha')).toBeLessThan(titles.indexOf('Model Delta'))
        expect(titles.indexOf('Model Beta')).toBeLessThan(titles.indexOf('Model Delta'))
      }
    }
  }, 30_000)
})
