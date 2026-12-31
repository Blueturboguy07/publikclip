// @vitest-environment jsdom
// UX53: A manual-join campaign (Clipster or Vyro) held ONLY by a brief that has not been read yet
// counts as open (never as skipped), shows "I joined this" and "Skip", and still displays the reason.
// Unread brief + any other hold, paused, unfair rules, marketplace off, user skip, closed, or a
// non-manual source are NOT counted as open by this rule.
import { cleanup, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { campaignRows } from '../src/desk/campaigns'
import type { RawCampaign, RawStatus } from '../src/desk/types'
import {
  goTab,
  installUxBBridge,
  makeBaseDesk,
  makeRng,
  open,
  settle,
  text,
  withAccounts
} from './ux-b-kit'

afterEach(cleanup)

const NOW = Date.parse('2026-12-28T12:00:00Z')
const CLIPSTER_UNREAD = 'Clipster brief: The full Clipster brief could not be read.'
const VYRO_UNREAD = 'vyro: signed-in brief and footage not read yet'

function makeCampaign(overrides: Partial<RawCampaign> = {}): RawCampaign {
  return {
    id: 'c-ux53',
    key: 'clipster:c-ux53',
    title: 'Sample Open Show',
    source: 'clipster',
    status: 'open',
    url: 'https://example.com/campaigns/sample',
    cpm: { youtube: 3.5 },
    need: { youtube: 2000 },
    min_views: 2000,
    ready: 0,
    posted: 0,
    paused: false,
    closed: false,
    blocked: '',
    ...overrides
  }
}

function pureRow(c: RawCampaign, expected?: RawStatus['expected']) {
  const status: RawStatus = expected ? { campaigns: [c], expected } : { campaigns: [c] }
  const [row] = campaignRows(status, [], NOW)
  return row
}

async function renderCampaignsWith(campaigns: RawCampaign[], expected?: RawStatus['expected']) {
  const run = await open({}, (fake) => {
    withAccounts([{ id: 'acc1', platform: 'youtube', handle: 'Test Channel', state: 'connected', posting: true }])(fake)
    fake.state.desk = makeBaseDesk({
      campaigns,
      ...(expected ? { expected } : {}),
      sources: { clipster: { live: campaigns.length } }
    })
    installUxBBridge(fake, {
      profit: { enabled: false, profile: 'max', ranking: [] }
    })
  })
  await goTab(run.user, 'Campaigns')
  await settle(60)
  return run
}

function findRenderedRow(title: string): HTMLElement {
  const items = [...document.querySelectorAll<HTMLElement>('ul.dk-rows > li')]
  const hit = items.find((li) => (li.querySelector('strong')?.textContent ?? '').trim() === title)
  if (!hit) throw new Error(`Row not found for title: ${title}`)
  return hit
}

describe('UX53 unread-brief manual-join campaigns: examples (pure data + rendered row)', () => {
  it('Clipster open campaign held only by unread brief counts as open, shows I joined this and Skip, and keeps the reason', async () => {
    const c = makeCampaign({
      id: 'c-clipster-unread',
      key: 'clipster:c-clipster-unread',
      title: 'Clipster Unread Brief Show',
      source: 'clipster',
      status: 'open',
      blocked: CLIPSTER_UNREAD
    })
    const row = pureRow(c)
    expect(row.standing).toBe('open')
    expect(row.why.join(' ')).toMatch(/brief/i)

    await renderCampaignsWith([c])
    const li = findRenderedRow('Clipster Unread Brief Show')
    const acts = within(li).getByRole('group', { name: 'Actions for Clipster Unread Brief Show' })
    expect(within(acts).getByRole('button', { name: /^I joined this$/i })).toBeTruthy()
    expect(within(acts).getByRole('button', { name: /^Skip$/i })).toBeTruthy()
    expect(within(acts).queryByRole('button', { name: /^Work on$/i })).toBeNull()
    expect(text(li)).toMatch(/brief/i)
  })

  it('Vyro open campaign held only by unread brief counts as open, shows I joined this and Skip, and keeps the reason', async () => {
    const c = makeCampaign({
      id: 'c-vyro-unread',
      key: 'vyro:c-vyro-unread',
      title: 'Vyro Unread Brief Show',
      source: 'vyro',
      status: 'open',
      blocked: VYRO_UNREAD
    })
    const row = pureRow(c)
    expect(row.standing).toBe('open')
    expect(row.why.join(' ')).toMatch(/brief/i)

    await renderCampaignsWith([c])
    const li = findRenderedRow('Vyro Unread Brief Show')
    const acts = within(li).getByRole('group', { name: 'Actions for Vyro Unread Brief Show' })
    expect(within(acts).getByRole('button', { name: /^I joined this$/i })).toBeTruthy()
    expect(within(acts).getByRole('button', { name: /^Skip$/i })).toBeTruthy()
    expect(within(acts).queryByRole('button', { name: /^Work on$/i })).toBeNull()
    expect(text(li)).toMatch(/brief/i)
  })

  it('unread brief plus account hold or gated hold is NOT counted as open', async () => {
    const acctHeld = makeCampaign({
      id: 'cx-acct-hold',
      key: 'clipster:cx-acct-hold',
      title: 'CX Account Hold',
      source: 'clipster',
      status: 'open',
      blocked: CLIPSTER_UNREAD
    })
    const gatedHeld = makeCampaign({
      id: 'cx-gated',
      key: 'vyro:cx-gated',
      title: 'CX Gated Hold',
      source: 'vyro',
      status: 'gated',
      blocked: VYRO_UNREAD,
      gated_why: 'min_views_too_high'
    })
    const expected: RawStatus['expected'] = [
      {
        account: 'Test Channel',
        platform: 'youtube',
        campaigns: [{ campaign: 'cx-acct-hold', title: 'CX Account Hold', blocked: 'campaign_ended' }]
      }
    ]

    expect(pureRow(acctHeld, expected).standing).toBe('skipped')
    expect(pureRow(gatedHeld).standing).toBe('skipped')

    await renderCampaignsWith([acctHeld, gatedHeld], expected)
    for (const title of ['CX Account Hold', 'CX Gated Hold']) {
      const li = findRenderedRow(title)
      expect(within(li).queryByRole('button', { name: /^I joined this$/i }), title).toBeNull()
      expect(within(li).queryByRole('button', { name: /^Skip$/i }), title).toBeNull()
    }
  })

  it('paused, unfair rule, marketplace off, user skip, closed, and non-manual source are NOT counted as open', async () => {
    const cases: Array<{ label: string; expectedStanding: 'skipped' | 'closed'; c: RawCampaign }> = [
      {
        label: 'paused campaign with unread brief',
        expectedStanding: 'skipped',
        c: makeCampaign({
          id: 'cx-paused',
          key: 'clipster:cx-paused',
          title: 'CX Paused Campaign',
          source: 'clipster',
          status: 'open',
          paused: true,
          paused_why: 'Paused by brand',
          blocked: CLIPSTER_UNREAD
        })
      },
      {
        label: 'status paused with unread brief',
        expectedStanding: 'skipped',
        c: makeCampaign({
          id: 'cx-status-paused',
          key: 'vyro:cx-status-paused',
          title: 'CX Status Paused',
          source: 'vyro',
          status: 'paused',
          blocked: VYRO_UNREAD
        })
      },
      {
        label: 'unfair rule',
        expectedStanding: 'skipped',
        c: makeCampaign({
          id: 'cx-unfair',
          key: 'vyro:cx-unfair',
          title: 'CX Unfair Rule',
          source: 'vyro',
          status: 'open',
          blocked: 'unfair rules: engagement_minimum'
        })
      },
      {
        label: 'marketplace off',
        expectedStanding: 'skipped',
        c: makeCampaign({
          id: 'cx-market-off',
          key: 'vyro:cx-market-off',
          title: 'CX Marketplace Off',
          source: 'vyro',
          status: 'open',
          blocked: 'marketplace off: vyro'
        })
      },
      {
        label: 'user skip',
        expectedStanding: 'skipped',
        c: makeCampaign({
          id: 'cx-user-skip',
          key: 'clipster:cx-user-skip',
          title: 'CX User Skip',
          source: 'clipster',
          status: 'open',
          blocked: 'not allowed: skipped by user'
        })
      },
      {
        label: 'closed campaign with unread brief',
        expectedStanding: 'closed',
        c: makeCampaign({
          id: 'cx-closed',
          key: 'clipster:cx-closed',
          title: 'CX Closed Campaign',
          source: 'clipster',
          status: 'open',
          closed: true,
          blocked: CLIPSTER_UNREAD
        })
      },
      {
        label: 'non-manual source (contentrewards) with unread brief',
        expectedStanding: 'skipped',
        c: makeCampaign({
          id: 'cx-non-manual',
          key: 'contentrewards:cx-non-manual',
          title: 'CX Non-Manual Source',
          source: 'contentrewards',
          status: 'open',
          blocked: CLIPSTER_UNREAD
        })
      }
    ]

    for (const item of cases) {
      const row = pureRow(item.c)
      expect(row.standing, item.label).toBe(item.expectedStanding)
      expect(row.standing, `${item.label} must not be open`).not.toBe('open')
    }

    await renderCampaignsWith(cases.map((x) => x.c))
    for (const item of cases) {
      const li = findRenderedRow(item.c.title)
      expect(within(li).queryByRole('button', { name: /^I joined this$/i }), item.label).toBeNull()
      if (item.expectedStanding === 'closed') {
        expect(within(li).queryByRole('group', { name: `Actions for ${item.c.title}` }), item.label).toBeNull()
      } else {
        expect(within(li).queryByRole('button', { name: /^Skip$/i }), item.label).toBeNull()
      }
    }
  })

  it('unread brief combined in blocked with unfair rule, marketplace off, user skip, or another hold is NOT counted as open', async () => {
    const combined: Array<{ label: string; c: RawCampaign }> = [
      {
        label: 'unread brief + unfair rule in blocked',
        c: makeCampaign({
          id: 'cx-comb-unfair',
          key: 'vyro:cx-comb-unfair',
          title: 'CX Combined Unfair',
          source: 'vyro',
          status: 'open',
          blocked: `${VYRO_UNREAD}; unfair rules: engagement_minimum`
        })
      },
      {
        label: 'unread brief + marketplace off in blocked',
        c: makeCampaign({
          id: 'cx-comb-market',
          key: 'vyro:cx-comb-market',
          title: 'CX Combined Market Off',
          source: 'vyro',
          status: 'open',
          blocked: `${VYRO_UNREAD}; marketplace off: vyro`
        })
      },
      {
        label: 'unread brief + user skip in blocked',
        c: makeCampaign({
          id: 'cx-comb-skip',
          key: 'clipster:cx-comb-skip',
          title: 'CX Combined User Skip',
          source: 'clipster',
          status: 'open',
          blocked: `${CLIPSTER_UNREAD}; not allowed: skipped by user`
        })
      },
      {
        label: 'unread brief + other hold in blocked',
        c: makeCampaign({
          id: 'cx-comb-other',
          key: 'clipster:cx-comb-other',
          title: 'CX Combined Other Hold',
          source: 'clipster',
          status: 'open',
          blocked: `${CLIPSTER_UNREAD}; campaign_ended`
        })
      }
    ]

    for (const item of combined) {
      const row = pureRow(item.c)
      expect(row.standing, item.label).toBe('skipped')
    }

    await renderCampaignsWith(combined.map((x) => x.c))
    for (const item of combined) {
      const li = findRenderedRow(item.c.title)
      expect(within(li).queryByRole('button', { name: /^I joined this$/i }), item.label).toBeNull()
    }
  })
})

describe('UX53 unread-brief rule: seeded generated test (pure data + rendered rows)', () => {
  it('matches the UX53 rule oracle across 80 seeded combinations and rendered rows', async () => {
    const next = makeRng(20261228)
    const pick = <T,>(arr: readonly T[]): T => arr[Math.floor(next() * arr.length)]!
    const chance = (p: number) => next() < p

    const sources = ['clipster', 'vyro', 'contentrewards', 'promotefun', 'tryshoot'] as const
    const statuses = ['open', 'open', 'paused', 'closed', 'joined'] as const
    const briefKinds = ['none', 'clipster', 'vyro'] as const
    const otherHolds = ['acct_hold', 'unfair', 'market_off', 'user_skip', 'gated'] as const

    const renderBatch: Array<{
      c: RawCampaign
      unreadOnlyOpen: boolean
      closedFinal: boolean
      expectedAcctHold: boolean
    }> = []
    let sawUnreadOnlyOpen = 0
    let sawUnreadBlockedCounterexample = 0

    for (let i = 0; i < 80; i++) {
      const source = pick(sources)
      const status = pick(statuses)
      const closed = chance(0.15)
      const paused = chance(0.18)
      const briefKind = pick(briefKinds)
      const extraHold = chance(0.5) ? 'none' : pick(otherHolds)

      const closedFinal = closed || status === 'closed'
      const effectiveStatus = !closedFinal && extraHold === 'gated' && status !== 'joined' ? 'gated' : status

      let blocked = ''
      if (briefKind === 'clipster') blocked = CLIPSTER_UNREAD
      else if (briefKind === 'vyro') blocked = VYRO_UNREAD

      if (extraHold === 'unfair') blocked = blocked ? `${blocked}; unfair rules: engagement_minimum` : 'unfair rules: engagement_minimum'
      else if (extraHold === 'market_off') blocked = blocked ? `${blocked}; marketplace off: ${source}` : `marketplace off: ${source}`
      else if (extraHold === 'user_skip') blocked = blocked ? `${blocked}; not allowed: skipped by user` : 'not allowed: skipped by user'

      const c = makeCampaign({
        id: `gen-${i}`,
        key: `${source}:gen-${i}`,
        title: `Gen Campaign ${i}`,
        source,
        status: effectiveStatus,
        closed: effectiveStatus === 'gated' ? false : closed,
        paused,
        paused_why: paused ? 'Paused by brand' : null,
        gated_why: effectiveStatus === 'gated' ? 'budget_exhausted' : null,
        blocked
      })

      const expected: RawStatus['expected'] | undefined =
        extraHold === 'acct_hold'
          ? [{ account: 'Test Channel', platform: 'youtube', campaigns: [{ campaign: c.id!, title: c.title, blocked: 'campaign_ended' }] }]
          : undefined

      const isManual = source === 'clipster' || source === 'vyro'
      const hasUnread = briefKind !== 'none'
      const hasOtherHold = extraHold !== 'none' || paused || effectiveStatus === 'paused'
      const unreadOnlyOpen = !closedFinal && effectiveStatus !== 'joined' && isManual && hasUnread && !hasOtherHold

      const row = pureRow(c, expected)

      if (closedFinal) {
        expect(row.standing, `case ${i} closed`).toBe('closed')
      } else if (unreadOnlyOpen) {
        sawUnreadOnlyOpen++
        expect(row.standing, `case ${i} unread-brief-only manual`).toBe('open')
        expect(row.why.join(' '), `case ${i} keeps unread reason`).toMatch(/brief/i)
      } else if (effectiveStatus !== 'joined' && hasUnread) {
        sawUnreadBlockedCounterexample++
        expect(row.standing, `case ${i} counterexample (${source}, ${effectiveStatus}, paused=${paused}, extra=${extraHold})`).toBe('skipped')
      } else if (effectiveStatus !== 'joined' && !hasUnread && hasOtherHold) {
        expect(row.standing, `case ${i} non-brief hold`).toBe('skipped')
      } else if (effectiveStatus !== 'joined' && !hasUnread && !hasOtherHold) {
        expect(row.standing, `case ${i} clean open`).toBe('open')
      }

      if (renderBatch.length < 16 && (unreadOnlyOpen || (hasUnread && !closedFinal && effectiveStatus !== 'joined') || closedFinal)) {
        renderBatch.push({ c, unreadOnlyOpen, closedFinal, expectedAcctHold: extraHold === 'acct_hold' })
      }
    }

    expect(sawUnreadOnlyOpen).toBeGreaterThanOrEqual(4)
    expect(sawUnreadBlockedCounterexample).toBeGreaterThanOrEqual(10)
    expect(renderBatch.length).toBeGreaterThanOrEqual(12)

    const batchExpected: RawStatus['expected'] = [
      {
        account: 'Test Channel',
        platform: 'youtube',
        campaigns: renderBatch
          .filter((b) => b.expectedAcctHold)
          .map((b) => ({ campaign: b.c.id!, title: b.c.title, blocked: 'campaign_ended' }))
      }
    ]

    await renderCampaignsWith(
      renderBatch.map((b) => b.c),
      batchExpected[0]!.campaigns!.length > 0 ? batchExpected : undefined
    )
    for (const item of renderBatch) {
      const li = findRenderedRow(item.c.title)
      if (item.closedFinal) {
        expect(within(li).queryByRole('button', { name: /^I joined this$/i }), item.c.title).toBeNull()
        expect(within(li).queryByRole('group', { name: `Actions for ${item.c.title}` }), item.c.title).toBeNull()
      } else if (item.unreadOnlyOpen) {
        const acts = within(li).getByRole('group', { name: `Actions for ${item.c.title}` })
        expect(within(acts).getByRole('button', { name: /^I joined this$/i }), item.c.title).toBeTruthy()
        expect(within(acts).getByRole('button', { name: /^Skip$/i }), item.c.title).toBeTruthy()
        expect(within(acts).queryByRole('button', { name: /^Work on$/i }), item.c.title).toBeNull()
        expect(text(li), item.c.title).toMatch(/brief/i)
      } else {
        expect(within(li).queryByRole('button', { name: /^I joined this$/i }), item.c.title).toBeNull()
      }
    }
  })
})
