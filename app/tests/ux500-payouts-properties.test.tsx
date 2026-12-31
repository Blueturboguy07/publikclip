// @vitest-environment jsdom
// Seeded property tests (one per rule) for UX500 through UX508 (docs/INVARIANTS.md).
// Every property uses a fixed seed (20261228) and exercises real public functions and rendered screens.
import { cleanup, render, screen, within } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ConnectDialog } from '../src/accounts/ConnectDialog'
import {
  PAYOUT_SITE_ORDER,
  PAYOUT_SITE_SPECS,
  buildVisiblePayouts,
  fmtPayoutAmount,
  fmtShortfall,
  isPayoutClaimable,
  totalClaimableUsd,
  type PayoutSite
} from '../src/desk/payouts'
import type { MarketplaceConnection, MarketplaceEarningsResult, PayoutRow } from '../src/types'
import { open, settle, text, withAccounts } from './au/kit'
import { atMinutesAgo, goTab, installUxBBridge, makeBaseDesk } from './ux-b-kit'

const SEED = 20261228

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function makeRow(site: PayoutSite, overrides: Partial<PayoutRow> = {}): PayoutRow {
  const spec = PAYOUT_SITE_SPECS[site]
  return {
    marketplace: site,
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
    sync_supported: site === 'clipster' || site === 'vyro' || site === 'contentrewards',
    has_signin: false,
    connection_status: 'not_connected',
    new_clips_enabled: true,
    read: false,
    last_synced_at: null,
    ready_to_claim_usd: null,
    shortfall_usd: null,
    waiting_usd: null,
    waiting_reason: null,
    waiting_until: null,
    paid_out_usd: null,
    min_payout_usd: spec.min_payout_usd,
    requirement: null,
    can_claim: false,
    visible: false,
    ...overrides
  }
}

function makeEarningsFromRows(payouts: PayoutRow[]): MarketplaceEarningsResult {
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
    claimable_usd: totalClaimableUsd(payouts)
  }
}

function compareExpectedOrder(a: PayoutRow, b: PayoutRow): number {
  const ca = isPayoutClaimable(a) ? 1 : 0
  const cb = isPayoutClaimable(b) ? 1 : 0
  if (ca !== cb) return cb - ca
  const ra = a.read && a.ready_to_claim_usd != null ? a.ready_to_claim_usd : -1
  const rb = b.read && b.ready_to_claim_usd != null ? b.ready_to_claim_usd : -1
  if (ra !== rb) return rb - ra
  const wa = a.read && a.waiting_usd != null ? a.waiting_usd : -1
  const wb = b.read && b.waiting_usd != null ? b.waiting_usd : -1
  if (wa !== wb) return wb - wa
  const pa = a.read && a.paid_out_usd != null ? a.paid_out_usd : -1
  const pb = b.read && b.paid_out_usd != null ? b.paid_out_usd : -1
  if (pa !== pb) return pb - pa
  return (
    PAYOUT_SITE_ORDER.indexOf(a.marketplace as PayoutSite) -
    PAYOUT_SITE_ORDER.indexOf(b.marketplace as PayoutSite)
  )
}

const siteStateArb = fc.record({
  hasSignin: fc.boolean(),
  newClipsEnabled: fc.boolean(),
  read: fc.boolean(),
  readyCents: fc.integer({ min: 0, max: 15000 }),
  waitingCents: fc.integer({ min: 0, max: 8000 }),
  paidCents: fc.integer({ min: 0, max: 8000 }),
  hasBlocker: fc.boolean()
})

// ===========================================================================
// UX500 seeded property: visibility predicate, switched-off sites, sort order
// ===========================================================================

describe('UX500-UX508 seeded property tests', () => {
  it('UX500 property: visible rows match has_signin or money > 0, off-switch never hides/disables, and sort order is exact', () => {
    fc.assert(
      fc.property(
        fc.record({
          clipster: siteStateArb,
          vyro: siteStateArb,
          clipping: siteStateArb,
          promotefun: siteStateArb,
          tryshoot: siteStateArb,
          contentrewards: siteStateArb
        }),
        states => {
          const rows: PayoutRow[] = PAYOUT_SITE_ORDER.map(site => {
            const st = states[site]
            const spec = PAYOUT_SITE_SPECS[site]
            const ready = st.read ? st.readyCents / 100 : null
            const waiting = st.read ? st.waitingCents / 100 : null
            const paid = st.read ? st.paidCents / 100 : null
            const belowMin = ready != null && spec.min_payout_usd != null && ready < spec.min_payout_usd
            const req = belowMin
              ? fmtShortfall(ready, spec.min_payout_usd!)
              : st.hasBlocker && ready != null && ready > 0
                ? 'Add bank account'
                : null
            const claimable =
              st.read && ready != null && ready > 0 && (spec.min_payout_usd == null || ready >= spec.min_payout_usd) && req == null
            const hasMoney = Math.max(ready ?? 0, waiting ?? 0, paid ?? 0) > 0
            const signedInStatus = site === 'clipping' ? 'self_reported' : 'connected'
            return makeRow(site, {
              has_signin: st.hasSignin,
              connection_status: st.hasSignin ? signedInStatus : 'not_connected',
              new_clips_enabled: st.newClipsEnabled,
              read: st.read,
              last_synced_at: st.read ? atMinutesAgo(3) : null,
              ready_to_claim_usd: ready,
              waiting_usd: waiting,
              paid_out_usd: paid,
              requirement: req,
              can_claim: claimable,
              visible: st.hasSignin || hasMoney
            })
          })

          const conns: MarketplaceConnection[] = PAYOUT_SITE_ORDER.map(site => ({
            marketplace: site,
            status: states[site].hasSignin ? (site === 'clipping' ? 'self_reported' : 'connected') : 'not_connected'
          }))

          const visible = buildVisiblePayouts(makeEarningsFromRows(rows), conns, null)
          const expectedVisibleSites = new Set(
            rows
              .filter(r => r.has_signin || Math.max(r.ready_to_claim_usd ?? 0, r.waiting_usd ?? 0, r.paid_out_usd ?? 0) > 0)
              .map(r => r.marketplace)
          )

          expect(new Set(visible.map(r => r.marketplace))).toEqual(expectedVisibleSites)

          // Verify deterministic lexicographic sort
          for (let i = 1; i < visible.length; i++) {
            expect(compareExpectedOrder(visible[i - 1], visible[i])).toBeLessThanOrEqual(0)
          }

          // Off-switch for new clips never hides a signed-in/funded site or blocks claiming
          for (const r of visible) {
            const orig = rows.find(x => x.marketplace === r.marketplace)!
            if (!orig.new_clips_enabled && orig.can_claim) {
              expect(isPayoutClaimable(r)).toBe(true)
            }
          }

          // Also verify derived path when earnings.payouts is absent (derived from by_marketplace + connections)
          const byMkt: Record<string, any> = {}
          for (const site of ['clipster', 'vyro', 'contentrewards'] as const) {
            const st = states[site]
            if (st.read) {
              byMkt[site] = {
                marketplace: site,
                total: 1,
                approved: 0,
                paid: 0,
                pending: 0,
                rejected: 0,
                accrued_gross_usd: st.waitingCents / 100,
                accrued_net_usd: st.waitingCents / 100,
                paid_usd: st.paidCents / 100,
                wallet_balance_usd: st.readyCents / 100,
                last_synced_at: atMinutesAgo(4)
              }
            }
          }
          const derived = buildVisiblePayouts(
            { ...makeEarningsFromRows([]), payouts: undefined, by_marketplace: byMkt },
            conns,
            null
          )
          for (let i = 1; i < derived.length; i++) {
            expect(compareExpectedOrder(derived[i - 1], derived[i])).toBeLessThanOrEqual(0)
          }
        }
      ),
      { seed: SEED, numRuns: 150 }
    )
  })

  // ===========================================================================
  // UX501 seeded property: unread never $0, estimates never enter claimable sum
  // ===========================================================================

  it('UX501 property: unread or null never formats as $0 and estimates never contribute to claimable total', () => {
    fc.assert(
      fc.property(
        fc.array(
          fc.record({
            read: fc.boolean(),
            valueCents: fc.option(fc.integer({ min: 0, max: 50000 }), { nil: null }),
            estCents: fc.integer({ min: 0, max: 50000 })
          }),
          { minLength: 1, maxLength: 5 }
        ),
        items => {
          const rows: PayoutRow[] = items.map((it, idx) => {
            const site = PAYOUT_SITE_ORDER[idx]
            const val = it.valueCents == null ? null : it.valueCents / 100
            const formatted = fmtPayoutAmount(val, it.read)
            if (!it.read || val == null) {
              expect(formatted).toBe('Not read yet')
              expect(formatted).not.toMatch(/\$0/)
            } else {
              const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(val)
              expect(formatted).toBe(usd)
            }
            const spec = PAYOUT_SITE_SPECS[site]
            const ready = it.read ? val : null
            const claimable =
              it.read && ready != null && ready > 0 && (spec.min_payout_usd == null || ready >= spec.min_payout_usd)
            return makeRow(site, {
              has_signin: true,
              read: it.read,
              ready_to_claim_usd: ready,
              waiting_usd: it.read ? it.estCents / 100 : null,
              paid_out_usd: it.read ? it.estCents / 100 : null,
              can_claim: claimable,
              visible: true
            })
          })

          const total = totalClaimableUsd(rows)
          const anyRead = rows.some(r => r.read)
          if (!anyRead) {
            expect(total).toBeNull()
          } else {
            const expectedCents = rows
              .filter(r => isPayoutClaimable(r) && r.ready_to_claim_usd != null)
              .reduce((acc, r) => acc + Math.round(r.ready_to_claim_usd! * 100), 0)
            expect(total).toBeCloseTo(expectedCents / 100, 6)
          }
        }
      ),
      { seed: SEED, numRuns: 150 }
    )
  })

  // ===========================================================================
  // UX502 seeded property: claimable predicate and exact single primary button
  // ===========================================================================

  it('UX502 property: isPayoutClaimable matches exact UX502 truth table across cents, minimums, and blockers', () => {
    fc.assert(
      fc.property(
        fc.boolean(),
        fc.option(fc.integer({ min: 100, max: 10000 }), { nil: null }),
        fc.oneof(
          fc.constant('exact_min' as const),
          fc.constant('one_cent_below' as const),
          fc.constant('one_cent_above' as const),
          fc.option(fc.integer({ min: -500, max: 20000 }), { nil: null })
        ),
        fc.option(fc.constantFrom('Add bank account', 'ID verification needed', '$1.17 of $10.00 ($8.83 short)'), {
          nil: null
        }),
        (read, minCents, readySpec, req) => {
          const readyCents =
            readySpec === 'exact_min'
              ? (minCents ?? 1000)
              : readySpec === 'one_cent_below'
                ? (minCents ?? 1000) - 1
                : readySpec === 'one_cent_above'
                  ? (minCents ?? 1000) + 1
                  : readySpec
          const ready = readyCents == null ? null : readyCents / 100
          const minUsd = minCents == null ? null : minCents / 100
          const expected =
            read && ready != null && ready > 0 && (minUsd == null || ready >= minUsd) && req == null
          expect(
            isPayoutClaimable({
              read,
              ready_to_claim_usd: ready,
              min_payout_usd: minUsd,
              requirement: req
            })
          ).toBe(expected)
        }
      ),
      { seed: SEED, numRuns: 200 }
    )
  })

  // ===========================================================================
  // UX503 seeded property: every marketplace opens strictly signed-in profile
  // ===========================================================================

  it('UX503 property: clicking Claim or Open payouts invokes connect_marketplace { marketplace, payouts: true } for bot-browser sites and opens https://clipping.net/c/discover for CLIPPING (SITE-8)', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.constantFrom<PayoutSite>(...PAYOUT_SITE_ORDER),
        fc.boolean(),
        async (site, claimable) => {
          cleanup()
          const payoutCalls: Array<{ marketplace: string; payouts?: boolean; accounts?: boolean }> = []
          const openerCalls: unknown[] = []
          const windowOpenSpy = vi.spyOn(window, 'open').mockImplementation(() => null)

          const isForbidden = site === 'clipping'
          const connStatus = isForbidden ? 'self_reported' : 'connected'
          const spec = PAYOUT_SITE_SPECS[site]
          const ready = claimable ? Math.max(spec.min_payout_usd ?? 15, 55) : 0
          const row = makeRow(site, {
            has_signin: true,
            connection_status: connStatus,
            read: true,
            last_synced_at: atMinutesAgo(2),
            ready_to_claim_usd: ready,
            waiting_usd: 0,
            paid_out_usd: 0,
            requirement: !claimable && spec.min_payout_usd != null ? fmtShortfall(0, spec.min_payout_usd) : null,
            can_claim: claimable,
            visible: true
          })

          const run = await open(
            { bot: { installed: true, running: true, pid: 100, posting_on: true }, setup: { has_gemini_key: true, onboarded: true } },
            fake => {
              withAccounts([{ id: 'yt_1', platform: 'youtube', handle: 'alpha', state: 'connected', active: true, posting: true }])(fake)
              fake.state.desk = makeBaseDesk({ payouts: { claimable_usd: totalClaimableUsd([row]), sites: [row] } } as Record<string, unknown>)
              installUxBBridge(fake, {
                connections: [{ marketplace: site, status: connStatus }],
                marketplaceEarnings: makeEarningsFromRows([row]) as unknown as Record<string, unknown>
              })
              fake.answers['marketplace_earnings'] = () => makeEarningsFromRows([row])
              fake.answers['connect_marketplace'] = (args: { marketplace: string; payouts?: boolean; accounts?: boolean }) => {
                payoutCalls.push({ marketplace: args?.marketplace, payouts: args?.payouts, accounts: args?.accounts })
                return null
              }
              fake.answers['plugin:opener|open_url'] = (args: unknown) => {
                openerCalls.push(args)
                return null
              }
            }
          )

          await goTab(run.user, 'Clips')
          await settle(30)
          await run.user.click(screen.getByRole('button', { name: /^Payouts/i }))
          await settle(40)

          const expectedLabel = claimable ? /^Claim$/i : /^Open payouts$/i
          const btn = screen.getByRole('button', { name: expectedLabel })
          await run.user.click(btn)
          await settle(30)

          if (isForbidden) {
            expect(payoutCalls).toEqual([])
            expect(openerCalls).toEqual([{ url: 'https://clipping.net/c/discover' }])
          } else {
            expect(payoutCalls).toEqual([{ marketplace: site, payouts: true, accounts: undefined }])
            expect(openerCalls).toEqual([])
          }
          expect(windowOpenSpy).not.toHaveBeenCalled()
          windowOpenSpy.mockRestore()
          cleanup()
        }
      ),
      { seed: SEED, numRuns: 10 }
    )
  })

  // ===========================================================================
  // UX504 seeded property: Home Ready to claim equals exact sum of claimable rows
  // ===========================================================================

  it('UX504 property: Home Ready to claim equals exact sum of claimable rows and Needs you lists one 1-click Claim per claimable site', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.record({
          vyroCents: fc.integer({ min: 0, max: 6000 }),
          clipsterCents: fc.integer({ min: 0, max: 9000 }),
          crCents: fc.integer({ min: 0, max: 6000 })
        }),
        async ({ vyroCents, clipsterCents, crCents }) => {
          cleanup()
          const pairs: Array<[PayoutSite, number]> = [
            ['vyro', vyroCents],
            ['clipster', clipsterCents],
            ['contentrewards', crCents]
          ]
          const rows = pairs.map(([site, cents]) => {
            const spec = PAYOUT_SITE_SPECS[site]
            const ready = cents / 100
            const minUsd = spec.min_payout_usd!
            const can = ready >= minUsd && ready > 0
            return makeRow(site, {
              has_signin: true,
              connection_status: 'connected',
              read: true,
              last_synced_at: atMinutesAgo(3),
              ready_to_claim_usd: ready,
              shortfall_usd: can ? null : Math.round((minUsd - ready) * 100) / 100,
              requirement: can ? null : fmtShortfall(ready, minUsd),
              waiting_usd: 0,
              paid_out_usd: 0,
              can_claim: can,
              visible: true
            })
          })

          const expectedClaimableRows = rows.filter(r => r.can_claim)
          const expectedSumCents = expectedClaimableRows.reduce(
            (acc, r) => acc + Math.round((r.ready_to_claim_usd ?? 0) * 100),
            0
          )

          const run = await open(
            { bot: { installed: true, running: true, pid: 100, posting_on: true }, setup: { has_gemini_key: true, onboarded: true } },
            fake => {
              withAccounts([{ id: 'yt_1', platform: 'youtube', handle: 'alpha', state: 'connected', active: true, posting: true }])(fake)
              fake.state.desk = makeBaseDesk({
                payouts: { claimable_usd: expectedSumCents / 100, sites: rows }
              } as Record<string, unknown>)
              installUxBBridge(fake, {
                connections: pairs.map(([m]) => ({ marketplace: m, status: 'connected' })),
                marketplaceEarnings: makeEarningsFromRows(rows) as unknown as Record<string, unknown>
              })
            }
          )

          await goTab(run.user, 'Home')
          await settle(40)

          const claimButtons = screen.queryAllByRole('button', { name: /^Claim$/i })
          expect(claimButtons.length).toBe(expectedClaimableRows.length)
          const bodyText = text(document.body)
          if (expectedSumCents > 0) {
            expect(bodyText).toContain('Ready to claim')
            expect(bodyText).toContain(`$${(expectedSumCents / 100).toFixed(2)}`)
          } else {
            expect(bodyText).not.toContain('Ready to claim')
          }
          cleanup()
        }
      ),
      { seed: SEED, numRuns: 8 }
    )
  })

  // ===========================================================================
  // UX505 seeded property: running bot live activity in TopBar in 0 clicks
  // ===========================================================================

  it('UX505 property: running unpaused bot shows live activity pill in TopBar on Home for every activity state', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.oneof(
          fc.record({ kind: fc.constant('slot' as const), minsAhead: fc.integer({ min: 15, max: 180 }) }),
          fc.record({ kind: fc.constant('queue' as const), count: fc.integer({ min: 1, max: 9 }) }),
          fc.record({ kind: fc.constant('campaigns' as const), count: fc.integer({ min: 1, max: 5 }) })
        ),
        async activity => {
          cleanup()
          const futureIso = new Date(Date.now() + (activity.kind === 'slot' ? activity.minsAhead : 30) * 60_000).toISOString()
          const deskOverrides: Record<string, unknown> =
            activity.kind === 'slot'
              ? { post_plan: [{ account: 'yt_1', platform: 'youtube', active: true, next_slot_at: futureIso }], clips: { ready: 0 }, campaigns: [] }
              : activity.kind === 'queue'
                ? { post_plan: [], clips: { ready: activity.count }, campaigns: [] }
                : { post_plan: [], clips: { ready: 0 }, campaigns: Array.from({ length: activity.count }, (_, i) => ({ id: `c${i}`, status: 'joined' })) }

          const run = await open(
            { bot: { installed: true, running: true, pid: 100, posting_on: true }, setup: { has_gemini_key: true, onboarded: true } },
            fake => {
              withAccounts([{ id: 'yt_1', platform: 'youtube', handle: 'alpha', state: 'connected', active: true, posting: true }])(fake)
              fake.state.desk = makeBaseDesk(deskOverrides)
              installUxBBridge(fake, {})
            }
          )

          await goTab(run.user, 'Home')
          await settle(40)

          const pill = document.querySelector<HTMLElement>('.acc-bot-activity')
          expect(pill).not.toBeNull()
          const pillText = text(pill!)
          if (activity.kind === 'slot') {
            expect(pillText).toMatch(/next post/i)
          } else if (activity.kind === 'queue') {
            expect(pillText).toMatch(new RegExp(`${activity.count}\\s+clip`, 'i'))
          } else {
            expect(pillText).toMatch(new RegExp(`${activity.count}\\s+active\\s+campaign`, 'i'))
          }
          cleanup()
        }
      ),
      { seed: SEED, numRuns: 8 }
    )
  })

  // ===========================================================================
  // UX506 seeded property: click budget <= C_max for claiming any claimable site
  // ===========================================================================

  it('UX506 property: claiming any claimable site from Home takes exactly 1 click (<= C_max=1)', async () => {
    await fc.assert(
      fc.asyncProperty(fc.constantFrom<PayoutSite>('clipster', 'vyro', 'contentrewards'), async site => {
        cleanup()
        const calls: Array<{ marketplace: string; payouts?: boolean }> = []
        const spec = PAYOUT_SITE_SPECS[site]
        const row = makeRow(site, {
          has_signin: true,
          connection_status: 'connected',
          read: true,
          last_synced_at: atMinutesAgo(1),
          ready_to_claim_usd: (spec.min_payout_usd ?? 10) + 15,
          can_claim: true,
          visible: true
        })

        const run = await open(
          { bot: { installed: true, running: true, pid: 100, posting_on: true }, setup: { has_gemini_key: true, onboarded: true } },
          fake => {
            withAccounts([{ id: 'yt_1', platform: 'youtube', handle: 'alpha', state: 'connected', active: true, posting: true }])(fake)
            fake.state.desk = makeBaseDesk({
              payouts: { claimable_usd: row.ready_to_claim_usd, sites: [row] }
            } as Record<string, unknown>)
            installUxBBridge(fake, {
              connections: [{ marketplace: site, status: 'connected' }],
              marketplaceEarnings: makeEarningsFromRows([row]) as unknown as Record<string, unknown>
            })
            fake.answers['connect_marketplace'] = (args: { marketplace: string; payouts?: boolean }) => {
              calls.push({ marketplace: args?.marketplace, payouts: args?.payouts })
              return null
            }
          }
        )

        await goTab(run.user, 'Home')
        await settle(40)

        let clicks = 0
        await run.user.click(screen.getByRole('button', { name: /^Claim$/i }))
        clicks += 1
        await settle(30)

        expect(clicks).toBeLessThanOrEqual(1)
        expect(calls).toEqual([{ marketplace: site, payouts: true }])
        cleanup()
      }),
      { seed: SEED, numRuns: 6 }
    )
  })

  // ===========================================================================
  // UX507 seeded property: exact-to-the-cent shortfall arithmetic & formatting
  // ===========================================================================

  it('UX507 property: fmtShortfall is exact to the cent for every 0 <= ready < min', () => {
    fc.assert(
      fc.property(
        fc.integer({ min: 100, max: 100000 }),
        fc.integer({ min: 0, max: 99999 }),
        (minCents, rawReadyCents) => {
          const readyCents = rawReadyCents % minCents
          const missingCents = minCents - readyCents
          const ready = readyCents / 100
          const min = minCents / 100
          const fmt = (c: number) => new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(c / 100)
          const expected = `${fmt(readyCents)} of ${fmt(minCents)} (${fmt(missingCents)} short)`
          expect(fmtShortfall(ready, min)).toBe(expected)
        }
      ),
      { seed: SEED, numRuns: 200 }
    )
  })

  // ===========================================================================
  // UX508 seeded property: switch dialog single Close across all 3 platforms
  // ===========================================================================

  it('UX508 property: ConnectDialog in switch mode has exactly one Close dismiss button (zero Cancel) for all platforms', () => {
    fc.assert(
      fc.property(
        fc.constantFrom<'youtube' | 'instagram' | 'tiktok'>('youtube', 'instagram', 'tiktok'),
        fc.string({ minLength: 2, maxLength: 14 }).map(s => s.replace(/[^a-z0-9_]/gi, '') || 'creator'),
        (platform, handle) => {
          cleanup()
          const fakeBridge = {
            connect: vi.fn(),
            signinStart: vi.fn(),
            signinStatus: vi.fn(),
            signinCancel: vi.fn(),
            check: vi.fn(),
            add: vi.fn()
          }
          render(
            <ConnectDialog
              open
              platform={platform}
              switchFrom={{ id: `${platform}_1`, platform, handle }}
              bridge={fakeBridge as never}
              onClose={vi.fn()}
              onDone={vi.fn()}
            />
          )
          const dlg = document.querySelector('dialog') as HTMLElement
          expect(dlg).not.toBeNull()
          expect(within(dlg).getAllByRole('button', { name: /^Close$/i }).length).toBe(1)
          expect(within(dlg).queryByRole('button', { name: /^Cancel$/i })).toBeNull()
          expect(dlg.querySelector('.acc-connect-acts')).not.toBeNull()
          cleanup()
        }
      ),
      { seed: SEED, numRuns: 24 }
    )
  })
})
