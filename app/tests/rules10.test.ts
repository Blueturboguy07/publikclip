// OP3, OP8, OP11 (needsKnown) and OP12 as written in docs/INVARIANTS.md at 0c8f854.
import * as fc from 'fast-check'
import { describe, expect, it } from 'vitest'
import { estimateOf, postEstimate, toDesk } from '../src/desk/model'
import type { RawPost, RawStatus } from '../src/desk/types'
import { NOW, ago } from './make'

const desk = (s: object) => toDesk({ time: ago(2), loop: { alive: true }, paused: false, blocks: [], muted: [], ...s } as unknown as RawStatus, NOW)

const made = fc.record({
  submission: fc.constantFrom('submitted', 'approved', 'paid', 'rejected'),
  net: fc.constantFrom<number | null | undefined>(undefined, null, 0, 0.01, 40),
  paidUsd: fc.constantFrom<number | null | undefined>(undefined, null, 0, 0.01, 40),
  warmup: fc.boolean(), unpaid: fc.boolean(), est: fc.integer({ min: 1, max: 500 })
})
type Made = typeof made extends fc.Arbitrary<infer T> ? T : never
const raw = (m: Made, i: number) => ({ id: i + 1, account: 'a', submission: m.submission, net_usd: m.net, paid_usd: m.paidUsd, warmup: m.warmup, unpaid: m.unpaid, views: 100, need: 10, est_usd: m.est })
/** pending and not settled (OP25) */
const counts = (m: Made) => m.submission === 'submitted' && !((m.net ?? 0) > 0) && !((m.paidUsd ?? 0) > 0)

describe('OP12 pending and not settled', () => {
  it('OP12 a post has an estimate only when it is pending and no amount of it is above 0', () => {
    fc.assert(fc.property(made.map(m => ({ ...m, warmup: false, unpaid: false })), m => {
      expect(postEstimate(raw(m, 0) as unknown as RawPost)).toBe(counts(m) ? m.est : null)
    }), { numRuns: 1000 })
  })
  it('OP12 approved, paid, and pending with an approved or a paid amount have none', () => {
    const base = { account: 'a', views: 100, need: 10, est_usd: 7 }
    for (const more of [{ submission: 'approved' }, { submission: 'paid' }, { submission: 'submitted', net_usd: 1 }, { submission: 'submitted', paid_usd: 1 }, { submission: 'approved', est_payable_usd: 7 }]) {
      expect(postEstimate({ ...base, ...more } as unknown as RawPost)).toBeNull()
    }
    expect(postEstimate({ ...base, submission: 'submitted', net_usd: 0, paid_usd: 0 } as unknown as RawPost)).toBe(7)
  })
})

describe('OP3 pending and not settled', () => {
  it('OP3 the estimate sums pending posts that are not settled, no warm-up, not unpaid; nothing else counts', () => {
    fc.assert(fc.property(fc.array(made, { minLength: 1, maxLength: 8 }), list => {
      const posts = list.map(raw)
      const w = list.filter(m => counts(m) && !m.warmup && !m.unpaid)
      const sum = w.reduce((n, m) => n + m.est, 0)
      const money = desk({ posts }).money
      expect([money.estimate, money.estimateWaiting, money.estimateLeftOut, money.estimatePosts]).toEqual([sum, w.length, 0, w.length])
      expect(estimateOf(posts as unknown as RawPost[]).sum).toBe(sum)
    }), { numRuns: 1500 })
  })
  it('OP3 only approved and paid posts: nothing waits, the estimate is a real 0', () => {
    const posts = ['approved', 'paid'].map((submission, i) => ({ id: i, submission, views: 100, need: 10, est_usd: 50 }))
    expect([desk({ posts }).money.estimate, desk({ posts }).money.estimateWaiting]).toEqual([0, 0])
  })
})

const acct = fc.constantFrom('a1', 'a2', 'a3', 'a4')
const notTable = fc.constantFrom<unknown>(null, undefined, 0, 3, 'x', false, true, [])
const table = fc.dictionary(acct, fc.constantFrom<unknown>(null, 0, 2, 9, -1, '3'))

describe('OP8 unknown counts', () => {
  it('OP8 without a table every account is unknown; a named null or invalid count is unknown; an account not named is 0', () => {
    fc.assert(fc.property(fc.oneof(notTable, table), fc.uniqueArray(acct, { minLength: 1 }), (today, plan) => {
      const d = desk({ posts_today: today, post_plan: plan.map(account => ({ account })) })
      const isTable = typeof today === 'object' && today !== null && !Array.isArray(today)
      for (const lane of d.lanes) {
        const t = today as Record<string, unknown>
        const want = !isTable ? null : !Object.hasOwn(t, lane.account) ? 0 : typeof t[lane.account] === 'number' && (t[lane.account] as number) >= 0 ? t[lane.account] : null
        expect(lane.today).toBe(want)
      }
    }), { numRuns: 800 })
  })
})

describe('OP11 needsKnown', () => {
  const list = fc.constantFrom<unknown>([], [{}], null, undefined)
  const needs = fc.constantFrom<unknown>([], [{ account: 'zz_a', code: 'login_required' }], null, undefined)
  it('OP11 unknown when blocks or muted is null or absent, or needs_you is null; the known entries stay', () => {
    fc.assert(fc.property(list, list, needs, fc.boolean(), (blocks, muted, needs_you, paused) => {
      const d = toDesk({ time: ago(1), loop: { alive: true }, paused, blocks, muted, needs_you } as unknown as RawStatus, NOW)
      expect(d.needsKnown).toBe(Array.isArray(blocks) && Array.isArray(muted) && needs_you !== null)
      if (paused) expect(d.needs.some(n => /paused/i.test(n.title))).toBe(true)
      if (Array.isArray(needs_you) && needs_you.length) expect(d.needs.some(n => n.title.includes('is signed out'))).toBe(true)
    }), { numRuns: 500 })
  })
  it('OP11 needs_you of another type is read as absent', () => {
    for (const needs_you of [0, false, 'x', {}]) {
      expect(toDesk({ time: ago(1), blocks: [], muted: [], needs_you } as unknown as RawStatus, NOW).needsKnown).toBe(true)
    }
  })
  it('OP11 blocks, muted or needs_you of another type never stops the screen', () => {
    const other = fc.constantFrom<unknown>(0, false, 'x', {}, 7)
    fc.assert(fc.property(other, other, other, (blocks, muted, needs_you) => {
      expect(() => toDesk({ time: ago(1), blocks, muted, needs_you } as unknown as RawStatus, NOW)).not.toThrow()
    }))
  })
})
