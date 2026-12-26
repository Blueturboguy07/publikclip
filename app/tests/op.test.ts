import * as fc from 'fast-check'
import { describe, expect, it } from 'vitest'
import { ageMinutes, estimateOf, fmtCount, fmtUsd, meter, needOf, num, plainReason, postEstimate, postState, toDesk, toPost } from '../src/desk/model'
import type { RawPost, RawStatus } from '../src/desk/types'
import { MIN, NOW, ago, count, junk, usd, wantNum } from './make'

const desk = (s: unknown) => toDesk(s as RawStatus, NOW)
const fresh = (o: Record<string, unknown> = {}) => ({ time: ago(2), loop: { alive: true }, paused: false, blocks: [], muted: [], ...o })
const post = (o: Record<string, unknown> = {}) => o as RawPost

describe('OP1', () => {
  it('OP1 each of paid, approved, pending comes only from its own input', () => {
    fc.assert(fc.property(junk, junk, junk, junk, (paid, approved, pending, est) => {
      const m = desk(fresh({ earnings: { paid_usd: paid, est_usd: est }, money: { approved_net_usd: approved, pending_net_usd: pending } })).money
      expect(m.paid).toBe(wantNum(paid))
      expect(m.approved).toBe(wantNum(approved))
      expect(m.pending).toBe(wantNum(pending))
    }))
  })
  it('OP1 an old snapshot without money blocks shows nothing as a number', () => {
    const m = desk({}).money
    expect([m.paid, m.approved, m.pending, m.estimate]).toEqual([null, null, null, null])
  })
  it('OP1 one real figure is not copied or summed into the others', () => {
    const m = desk(fresh({ earnings: { paid_usd: 12.5 }, money: { approved_net_usd: 3 } })).money
    expect([m.paid, m.approved, m.pending, m.estimate]).toEqual([12.5, 3, null, null])
  })
})

describe('OP2', () => {
  it('OP2 num keeps finite non-negative numbers and nothing else', () => {
    fc.assert(fc.property(junk, v => { expect(num(v)).toBe(wantNum(v)) }), { numRuns: 1000 })
  })
  it('OP2 unknown is the word Unknown and a real zero is not', () => {
    expect(fmtUsd(null)).toBe('Unknown')
    expect(fmtCount(null)).toBe('Unknown')
    expect(fmtUsd(0)).toContain('0')
    expect(fmtCount(0)).toBe('0')
  })
  it('OP2 a known number never reads as Unknown and keeps its size', () => {
    fc.assert(fc.property(usd, v => {
      const shown = fmtUsd(v)
      expect(shown).toContain('$')
      expect(Math.abs(Number(shown.replace(/[$,]/g, '')) - v)).toBeLessThanOrEqual(0.5)
    }))
  })
})

/** A post built so that its own estimate is known from the rule. */
type Made = { raw: RawPost; counted: boolean; want: number | null }
const made: fc.Arbitrary<Made> = fc.record({
  state: fc.constantFrom('submitted', 'approved', 'paid', 'rejected'),
  threshold: fc.constantFrom<'need' | 'need0' | 'min' | 'none'>('need', 'need0', 'min', 'none'),
  n: fc.integer({ min: 1, max: 100_000 }),
  views: fc.option(fc.integer({ min: 0, max: 200_000 }), { nil: null }),
  est: fc.option(usd, { nil: null })
}).map(({ state, threshold, n, views, est }) => {
  const raw: Record<string, unknown> = { account: 'acct-a', submission: state, views, est_usd: est, campaign: 'Made Up Show' }
  if (threshold === 'need') raw.need = n
  if (threshold === 'need0') { raw.need = 0; raw.min_views = n }
  if (threshold === 'min') { raw.need = null; raw.min_views = n }
  if (threshold === 'none') raw.need = null
  const counted = state === 'submitted'
  const known = threshold === 'need' || threshold === 'min'
  const want = !counted || views === null || !known ? null : views < n ? 0 : threshold === 'need' ? est : null
  return { raw: raw as RawPost, counted, want }
})

describe('OP12', () => {
  it('OP12 estimate of one post follows state, views and smallest payout', () => {
    fc.assert(fc.property(made, m => { expect(postEstimate(m.raw)).toBe(m.want) }), { numRuns: 1000 })
  })
  it('OP12 below the smallest payout is no money, even if the bot sends an estimate', () => {
    expect(postEstimate(post({ submission: 'submitted', need: 5000, views: 4999, est_usd: 7 }))).toBe(0)
    expect(postEstimate(post({ submission: 'submitted', need: 5000, views: 5000, est_usd: 7 }))).toBe(7)
  })
  it('OP12 a rejected post never has an estimate', () => {
    expect(postEstimate(post({ submission: 'submitted', market_status: 'rejected', need: 1, views: 10, est_usd: 7 }))).toBeNull()
  })
  it('OP12 views not read with est_usd 0.0 is unknown, not zero', () => {
    expect(postEstimate(post({ submission: 'submitted', need: 100, views: null, est_usd: 0 }))).toBeNull()
  })
  it('OP12 strings are not numbers', () => {
    expect(postEstimate(post({ submission: 'submitted', need: '100', views: 500, est_usd: 2 }))).toBeNull()
    expect(postEstimate(post({ submission: 'submitted', need: 100, views: '500', est_usd: 2 }))).toBeNull()
    expect(postEstimate(post({ submission: 'submitted', need: 100, views: 500, est_usd: '2' }))).toBeNull()
  })
})

describe('OP3', () => {
  it('OP3 estimate is the sum of the known post estimates and counts those left out', () => {
    fc.assert(fc.property(fc.array(made, { minLength: 1, maxLength: 25 }), junk, (ms, botEst) => {
      const posts = ms.map(m => m.raw)
      const known = ms.filter(m => m.counted && m.want !== null)
      const left = ms.filter(m => m.counted && m.want === null).length
      const d = desk(fresh({ posts, earnings: { est_usd: botEst } })).money
      const e = estimateOf(posts)
      if (known.length) {
        const sum = known.reduce((a, m) => a + (m.want as number), 0)
        expect(d.estimate).toBeCloseTo(sum, 6)
        expect(e.sum).toBeCloseTo(sum, 6)
        expect(d.estimateLeftOut).toBe(left)
        expect(e.leftOut).toBe(left)
      } else if (ms.some(m => m.counted)) {
        // every counted post is unknown
        expect(d.estimate).toBeNull()
        expect(e.sum).toBeNull()
      }
    }), { numRuns: 1000 })
  })
  it('OP3 unknown without the full list, whatever the recent posts and earnings.est_usd say', () => {
    const recent = [{ account: 'a', submission: 'submitted', need: 10, views: 100, est_usd: 4 }]
    expect(desk(fresh({ recent_posts: recent, earnings: { est_usd: 99 } })).money.estimate).toBeNull()
  })
  it('OP3 unknown when no post carries a need field', () => {
    const posts = [{ account: 'a', submission: 'submitted', min_views: 1000, views: 5, est_usd: 4 }]
    expect(desk(fresh({ posts, earnings: { est_usd: 99 } })).money.estimate).toBeNull()
  })
})

describe('OP4', () => {
  it('OP4 unread views mean no view time and no estimate', () => {
    fc.assert(fc.property(fc.constantFrom<unknown>(null, undefined, '5', -1, NaN), usd, count, (views, est, need) => {
      const p = toPost(post({ views, views_at: ago(5), submission: 'submitted', need, est_usd: est }), {}, 0)
      expect([p.views, p.viewsAt, p.estimate]).toEqual([null, null, null])
    }))
  })
  it('OP4 read views of zero keep their time', () => {
    const p = toPost(post({ views: 0, views_at: ago(5) }), {}, 0)
    expect(p.views).toBe(0)
    expect(p.viewsAt).toBe(ago(5))
  })
})

const anyCase = (s: string) => fc.constantFrom(s, s.toUpperCase(), s[0].toUpperCase() + s.slice(1))
const word = (...w: string[]) => fc.oneof(...w.map(anyCase))

describe('OP5', () => {
  it('OP5 first matching line wins', () => {
    fc.assert(fc.property(
      fc.record({
        status: fc.option(word('pending', 'unknown', 'lost', 'failed', 'failed_safe', 'posted'), { nil: undefined }),
        own: fc.option(word('paid', 'rejected', 'approved', 'submitted', 'not needed', 'none', 'expired', 'queued', 'error'), { nil: undefined }),
        market: fc.option(word('pending', 'approved', 'rejected', 'missing_on_cr', 'weird'), { nil: undefined }),
        payout: fc.option(word('paid', 'complete', 'completed', 'processing', 'unpaid'), { nil: undefined }),
        warmup: fc.constantFrom(true, false, undefined),
        camp: fc.constantFrom('Made Up Show', 'warm-up', 'warm-up: Some Person', undefined)
      }),
      ({ status, own, market, payout, warmup, camp }) => {
        const low = (v?: string) => v?.toLowerCase()
        const s = low(status), o = low(own), m = low(market), p = low(payout)
        const warm = warmup === true || camp === 'warm-up' || (camp?.startsWith('warm-up: ') ?? false)
        const delivery = { pending: 'posting', unknown: 'unconfirmed', lost: 'lost' }[s ?? '']
        const want = s === 'failed' || s === 'failed_safe' ? 'failed'
          : o === 'paid' || ['paid', 'complete', 'completed'].includes(p ?? '') ? 'paid'
          : m === 'rejected' || o === 'rejected' ? 'rejected'
          : m === 'missing_on_cr' ? 'unknown'
          : m === 'approved' || o === 'approved' ? 'approved'
          : o === 'submitted' ? 'pending'
          : delivery ? delivery
          : o === 'expired' ? 'not_submitted'
          : warm ? 'warmup'
          : o === 'not needed' ? 'no_campaign'
          : o === 'none' ? (camp ? 'not_submitted' : 'no_campaign')
          : 'unknown'
        expect(postState(post({ status, submission: own, market_status: market, payout_status: payout, warmup, campaign: camp }))).toBe(want)
      }), { numRuns: 4000 })
  })
  it('OP5 a post the marketplace no longer lists says so', () => {
    expect(toPost(post({ submission: 'submitted', market_status: 'missing_on_cr' }), {}, 0).reason).toBe('The marketplace does not list it any more')
  })
  it('OP5 a post with nothing said about it never counts as money', () => {
    expect(['paid', 'approved', 'pending', 'rejected']).not.toContain(postState(post({ campaign: 'X' })))
  })
})

describe('OP6', () => {
  it('OP6 need, else the stated minimum, and 0 means unknown', () => {
    fc.assert(fc.property(junk, junk, (need, min) => {
      const n = wantNum(need) ?? wantNum(min)
      expect(needOf(post({ need, min_views: min }))).toBe(n === 0 ? null : n)
    }), { numRuns: 1000 })
  })
  it('OP6 the post says whether the number is exact or a lower bound', () => {
    fc.assert(fc.property(fc.integer({ min: 1, max: 1e6 }), n => {
      const exact = toPost(post({ need: n, min_views: 1 }), {}, 0)
      const bound = toPost(post({ min_views: n }), {}, 0)
      expect([exact.need, exact.needExact]).toEqual([n, true])
      expect([bound.need, bound.needExact]).toEqual([n, false])
    }))
  })
})

describe('OP7', () => {
  it('OP7 age in minutes, never negative, unknown beyond 5 minutes ahead', () => {
    fc.assert(fc.property(fc.integer({ min: -100_000, max: 5_000_000 }), minutes => {
      const got = ageMinutes(ago(minutes), NOW)
      if (minutes < -5) expect(got).toBeNull()
      else expect(Math.abs((got as number) - Math.max(0, minutes))).toBeLessThan(1)
    }), { numRuns: 1000 })
  })
  it('OP7 absent or unreadable times are unknown', () => {
    for (const t of [null, undefined, '', 'yesterday', 'not a time']) expect(ageMinutes(t, NOW)).toBeNull()
  })
  it('OP7 stale exactly when the age is unknown or above 30', () => {
    fc.assert(fc.property(fc.integer({ min: -60, max: 200 }), m => {
      expect(desk(fresh({ time: ago(m) })).stale).toBe(m < -5 || m > 30)
    }))
    expect(desk(fresh({ time: ago(30) })).stale).toBe(false)
    expect(desk(fresh({ time: ago(30.5) })).stale).toBe(true)
    expect(desk({}).stale).toBe(true)
  })
  it('OP7 views are old exactly when unknown or above 720 minutes', () => {
    fc.assert(fc.property(fc.integer({ min: -60, max: 2000 }), m => {
      expect(desk(fresh({ earnings: { last_tracked: ago(m) } })).views.old).toBe(m < -5 || m > 720)
    }))
    expect(desk(fresh({ earnings: { last_tracked: ago(720) } })).views.old).toBe(false)
    expect(desk(fresh({ earnings: { last_tracked: ago(721) } })).views.old).toBe(true)
    expect(desk(fresh()).views.old).toBe(true)
  })
  it('OP7 five minutes ahead is still now, six is unknown', () => {
    expect(ageMinutes(new Date(NOW + 5 * MIN).toISOString(), NOW)).toBe(0)
    expect(ageMinutes(new Date(NOW + 6 * MIN).toISOString(), NOW)).toBeNull()
  })
})

const acct = fc.constantFrom('a1', 'a2', 'a3', 'a4', 'a5', 'a6')

describe('OP8', () => {
  it('OP8 posts today: unknown without the table, else the number, else 0', () => {
    fc.assert(fc.property(
      fc.option(fc.dictionary(acct, fc.integer({ min: 0, max: 20 })), { nil: undefined }),
      fc.uniqueArray(acct, { minLength: 1 }),
      (today, plan) => {
        const d = desk(fresh({ posts_today: today, post_plan: plan.map(account => ({ account })) }))
        for (const lane of d.lanes) expect(lane.today).toBe(today === undefined ? null : Object.hasOwn(today, lane.account) ? today[lane.account] : 0)
      }))
  })
  it('OP8 a count sent as text is never converted', () => {
    const d = desk(fresh({ posts_today: { a1: '3' }, post_plan: [{ account: 'a1' }] }))
    expect([0, null]).toContain(d.lanes[0].today)
  })
})

describe('OP9', () => {
  it('OP9 accounts once in the order plan, today, posts; every post in one lane, oldest first', () => {
    const posted = fc.record({ account: acct, when: fc.integer({ min: 1, max: 100_000 }) })
    fc.assert(fc.property(fc.array(acct, { maxLength: 6 }), fc.uniqueArray(acct, { maxLength: 6 }), fc.uniqueArray(posted, { maxLength: 15, selector: p => p.when }), (plan, today, ps) => {
      const recent = ps.map((p, i) => ({ id: i + 1, account: p.account, posted_at: ago(p.when), url: `https://youtu.be/vid${i}` }))
      const d = desk(fresh({ post_plan: plan.map(account => ({ account })), posts_today: Object.fromEntries(today.map(a => [a, 1])), recent_posts: recent }))
      expect(d.lanes.map(l => l.account)).toEqual([...new Set([...plan, ...today, ...ps.map(p => p.account)])])
      for (const lane of d.lanes) {
        const want = ps.filter(p => p.account === lane.account).sort((x, y) => y.when - x.when).map(p => ago(p.when))
        expect(lane.posts.map(p => p.postedAt)).toEqual(want)
      }
    }))
  })
})

describe('OP10', () => {
  it('OP10 next slot: time, then clip title, else campaign', () => {
    const d = desk(fresh({ post_plan: [
      { account: 'a1', next_slot_at: ago(-90), clip_title: 'The clip', campaign: 'Camp' },
      { account: 'a2', campaign: 'Camp only' },
      { account: 'a3' }
    ] }))
    expect(d.lanes.map(l => [l.next.at, l.next.clip])).toEqual([[ago(-90), 'The clip'], [null, 'Camp only'], [null, null]])
  })
  it('OP10 a reason the app does not know is shown as the bot wrote it', () => {
    fc.assert(fc.property(fc.stringMatching(/^zq[a-z]{3,10} qz[a-z]{3,10}$/), r => {
      expect(plainReason(r)).toBe(r)
      expect(desk(fresh({ post_plan: [{ account: 'a1', reason: r }] })).lanes[0].next.why).toBe(r)
    }))
  })
})

describe('OP11', () => {
  const block = fc.record({ account: acct, kind: fc.constantFrom('login', 'captcha', 'zz_other'), detail: fc.constant('RAWERR-block-77') })
  const mute = fc.record({
    lane: fc.constantFrom('post', 'clip', 'research'), status: fc.constantFrom('needs_owner', 'cooling', 'ok'),
    error: fc.constant('RAWERR-mute-88'), sig: fc.constant('zz-sig'), muted_at: fc.constant(ago(100))
  })
  it('OP11 one entry per stop, none otherwise, raw text kept aside', () => {
    fc.assert(fc.property(
      fc.constantFrom(2, 31, 5000), fc.boolean(), fc.boolean(), fc.uniqueArray(block, { maxLength: 3, selector: b => `${b.account}|${b.kind}` }), fc.array(mute, { maxLength: 4 }),
      (age, alive, paused, blocks, muted) => {
        const d = desk({ time: ago(age), loop: { alive }, paused, blocks, muted })
        // none of these stops is on purpose, so each one that needs the owner is in the list
        const want = (age > 30 ? 1 : alive ? 0 : 1) + (paused ? 1 : 0) + blocks.length + muted.filter(m => m.status === 'needs_owner').length
        expect(d.needs.length).toBe(want)
        expect(d.needsKnown).toBe(true)
        for (const n of d.needs) {
          expect(n.title.length).toBeGreaterThan(0)
          expect(n.next.length).toBeGreaterThan(0)
          expect(`${n.title} ${n.act} ${n.next}`).not.toContain('RAWERR')
        }
        expect(new Set(d.needs.map(n => n.id)).size).toBe(d.needs.length)
      }))
  })
  it('OP11 known only when both lists are lists', () => {
    fc.assert(fc.property(fc.constantFrom<unknown>([], null, undefined, 'none', 0, {}), fc.constantFrom<unknown>([], null, undefined, 'none', 0, {}), (blocks, muted) => {
      const d = desk({ time: ago(1), loop: { alive: true }, blocks, muted })
      expect(d.needsKnown).toBe(Array.isArray(blocks) && Array.isArray(muted))
    }))
  })
  it('OP11 a stop the owner made asks nothing of the owner', () => {
    const d = desk(fresh({ muted: [{ lane: 'post', status: 'needs_owner', on_purpose: true, error: 'x', sig: 's', muted_at: ago(9) }] }))
    // OS7: never in "Needs you", exactly one line of its own
    expect(d.needs).toHaveLength(0)
    expect(d.resting).toEqual(['Posting: stopped on purpose'])
  })
})

describe('OP13', () => {
  it('OP13 a rate only when exactly one campaign has the title', () => {
    const camp = fc.record({ title: fc.constantFrom('Same Title', 'Other'), cpm: fc.record({ youtube: usd, instagram: usd }, { requiredKeys: [] }) })
    fc.assert(fc.property(fc.array(camp, { maxLength: 4 }), fc.constantFrom('youtube', 'instagram'), (campaigns, platform) => {
      const hits = campaigns.filter(c => c.title === 'Same Title')
      const want = hits.length === 1 ? (hits[0].cpm[platform] ?? null) : null
      expect(toPost(post({ campaign: 'Same Title', platform }), { campaigns } as RawStatus, 0).rate).toBe(want)
    }), { numRuns: 800 })
  })
  it('OP13 a campaign that pays $0 is 0, not unknown, and two of one title give nothing', () => {
    const one = { campaigns: [{ title: 'T', cpm: { youtube: 0 } }] }
    const two = { campaigns: [{ title: 'T', cpm: { youtube: 2 } }, { title: 'T', cpm: { youtube: 2 } }] }
    expect(toPost(post({ campaign: 'T', platform: 'youtube' }), one, 0).rate).toBe(0)
    expect(toPost(post({ campaign: 'T', platform: 'youtube' }), two, 0).rate).toBeNull()
  })
})

describe('OP14', () => {
  it('OP14 bar length is min(1, v / top), 0 for no scale', () => {
    fc.assert(fc.property(count, count, (v, top) => {
      expect(meter(v, top)).toBeCloseTo(top === 0 ? 0 : Math.min(1, v / top), 10)
    }))
    expect(meter(5, 0)).toBe(0)
    expect(meter(0, 0)).toBe(0)
  })
})
