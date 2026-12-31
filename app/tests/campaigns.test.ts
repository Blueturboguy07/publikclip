import * as fc from 'fast-check'
import { describe, expect, it } from 'vitest'
import { budgetLeft, campaignRows, failedChecks, whyBlocked } from '../src/desk/campaigns'
import type { RawStatus } from '../src/desk/types'
import { NOW, campaign, junk, usd, wantNum } from './make'

const rows = (campaigns: unknown[], app = [] as ReturnType<typeof campaign>[]) => campaignRows({ campaigns } as RawStatus, app, NOW)

describe('CA1', () => {
  it('CA1 joined by marketplace and title only when that pair is once on each side', () => {
    const title = fc.constantFrom('Alpha', 'Beta', 'Gamma')
    const source = fc.constantFrom('vyro', 'clipster')
    const item = fc.record({ title, source })
    fc.assert(fc.property(fc.array(item, { maxLength: 5 }), fc.array(item, { maxLength: 5 }), (bot, app) => {
      const key = (c: { title: string; source: string }) => `${c.source}|${c.title}`
      const n = (list: typeof bot, k: string) => list.filter(c => key(c) === k).length
      const joined = bot.filter(c => n(bot, key(c)) === 1 && n(app, key(c)) === 1).length
      const out = rows(bot, app.map((c, i) => campaign({ ...c, id: `app${i}` })))
      expect(out.length).toBe(bot.length + app.length - joined)
      expect(new Set(out.map(r => r.id)).size).toBe(out.length)
    }), { numRuns: 1000 })
  })
  it('CA1 joined by id even when the titles differ, and the bot fields win', () => {
    const out = rows(
      [{ key: 'k1', title: 'Bot title', source: 'vyro', max_payout: 100 }],
      [campaign({ id: 'k1', title: 'App title', max_payout_per_clip: 5, budget_total: 50, budget_spent: 10 })]
    )
    expect(out).toHaveLength(1)
    expect([out[0].title, out[0].maxPayout, out[0].budgetLeft]).toEqual(['Bot title', 100, 40])
    expect(out[0].app?.id).toBe('k1')
  })
  it('CA1 the app fills only what the bot does not know', () => {
    const [r] = rows([{ title: 'Alpha', source: 'vyro' }], [campaign({ title: 'Alpha', max_payout_per_clip: 5, url: 'https://example.com/x' })])
    expect([r.maxPayout, r.url]).toEqual([5, 'https://example.com/x'])
  })
  it('CA1 two bot campaigns with one title stay two, and the app one is not glued to either', () => {
    const out = rows([{ title: 'Alpha', source: 'vyro' }, { title: 'Alpha', source: 'vyro' }], [campaign({ title: 'Alpha', max_payout_per_clip: 5 })])
    expect(out).toHaveLength(3)
    expect(out.filter(r => r.app === null)).toHaveLength(2)
  })
})

describe('CA2', () => {
  it('CA2 budget left is total minus spent, never below 0, unknown if either is', () => {
    fc.assert(fc.property(fc.oneof(junk, usd), fc.oneof(junk, usd), (total, spent) => {
      const t = wantNum(total)
      const s = wantNum(spent)
      expect(budgetLeft(total, spent)).toBe(t === null || s === null ? null : Math.max(0, t - s))
    }), { numRuns: 1000 })
  })
  it('CA2 an overspent campaign has 0 left, an unread one is unknown', () => {
    expect(budgetLeft(100, 140)).toBe(0)
    expect(budgetLeft(100, 0)).toBe(100)
    expect(budgetLeft(100, null)).toBeNull()
    expect(budgetLeft('100', 1)).toBeNull()
  })
})

describe('CA3', () => {
  it('CA3 per platform need is exact, else the minimum as a lower bound, 0 is unknown', () => {
    const t = fc.constantFrom<number | null | undefined>(undefined, null, 1, 5000, 100_000)
    fc.assert(fc.property(t, t, fc.constantFrom<number | null | undefined>(undefined, null, 0, 700), (yt, ig, min) => {
      const need: Record<string, number | null> = {}
      if (yt !== undefined) need.youtube = yt
      if (ig !== undefined) need.instagram = ig
      const [r] = rows([{ title: 'A', source: 'vyro', cpm: { youtube: 1, instagram: 2 }, need, min_views: min }])
      for (const [platform, n] of [['youtube', yt], ['instagram', ig]] as const) {
        const rate = r.rates.find(x => x.platform === platform)!
        if (typeof n === 'number') expect([rate.need, rate.needExact]).toEqual([n, true])
        else if (min) expect([rate.need, rate.needExact]).toEqual([min, false])
        else expect(rate.need).toBeNull()
      }
    }))
  })
  it('CA3 a need of 0 is never shown as an exact 0 views', () => {
    const [r] = rows([{ title: 'A', source: 'vyro', cpm: { youtube: 1 }, need: { youtube: 0 }, min_views: 0 }])
    expect(r.rates[0].need).toBeNull()
  })
})

describe('CA5', () => {
  const code = fc.stringMatching(/^zz[a-z]{2,6}(_[a-z]{2,6}){1,3}$/)
  it('CA5 CA13 an unknown code gives a reason, "Reason unknown" in the row, and stays whole for the dialog', () => {
    fc.assert(fc.property(code, c => {
      expect(whyBlocked(c)).toEqual(['Reason unknown'])
      const [r] = rows([{ title: 'A', source: 'vyro', status: 'joined', blocked: c }])
      expect([r.why, r.codes]).toEqual([['Reason unknown'], [c]])
    }))
  })
  it('CA5 CA13 every one of several codes is its own entry in the dialog', () => {
    const [r] = rows([{ title: 'A', source: 'vyro', status: 'joined', blocked: 'zz_first_code, zz_second_code' }])
    expect([r.why, r.codes]).toEqual([['Reason unknown'], ['zz_first_code', 'zz_second_code']])
  })
  it('CA5 nothing blocking means no reason', () => {
    for (const v of [undefined, null, '']) expect(whyBlocked(v)).toEqual([])
  })
})

describe('CA6', () => {
  it('CA6 name and count pairs, largest first, other forms left out', () => {
    const good = fc.record({ what: fc.stringMatching(/^[a-z]{2,8}(_[a-z]{2,5})?$/), n: fc.integer({ min: 1, max: 500 }) })
    const bad = fc.constantFrom('noisy', '12', 'x y z', '')
    fc.assert(fc.property(fc.uniqueArray(good, { maxLength: 6, selector: g => g.n }), fc.array(bad, { maxLength: 3 }), fc.integer({ min: 0, max: 6 }), (goods, bads, at) => {
      const parts = goods.map(g => `${g.what} ${g.n}`)
      parts.splice(at, 0, ...bads)
      const got = failedChecks(parts.join(', '))
      const want = [...goods].sort((a, b) => b.n - a.n)
      expect(got.map(g => g.n)).toEqual(want.map(g => g.n))
      got.forEach((g, i) => expect(g.what.replace(/[_ ]/g, '')).not.toBe(''))
    }))
    expect(failedChecks('a 7, b 1').map(f => f.n)).toEqual([7, 1])
    expect(failedChecks('b 1, a 7').map(f => f.n)).toEqual([7, 1])
    for (const v of [undefined, null, '', 7, {}]) expect(failedChecks(v)).toEqual([])
  })
})

describe('CA7', () => {
  it('CA7 highest dollars first; at one rate the platform with known views needed comes first', () => {
    const p = fc.record({ usd: fc.constantFrom(0, 0.5, 1, 3), need: fc.constantFrom<number | null>(null, 1000) })
    fc.assert(fc.property(fc.array(p, { minLength: 2, maxLength: 3 }), ps => {
      const names = ['youtube', 'instagram', 'tiktok']
      const cpm = Object.fromEntries(ps.map((x, i) => [names[i], x.usd]))
      const need = Object.fromEntries(ps.map((x, i) => [names[i], x.need]))
      const got = rows([{ title: 'A', source: 'vyro', cpm, need }])[0].rates
      expect(got.map(r => [r.usd, r.need !== null])).toEqual([...ps].sort((a, b) => b.usd - a.usd || Number(b.need !== null) - Number(a.need !== null)).map(x => [x.usd, x.need !== null]))
    }))
  })
})

describe('CA8', () => {
  it('CA8 ordered by standing, ready, posted, highest rate, title', () => {
    // CA4 gives each of these its standing: the rank is the order CA8 names
    const c = fc.record({
      st: fc.constantFrom(
        { status: 'joined', paused: false, closed: false, blocked: '', rank: 0, needsReady: true },
        { status: 'joined', paused: undefined, closed: undefined, blocked: '', rank: 1, needsReady: false },
        { status: 'joined', paused: false, closed: false, blocked: 'zz_x', rank: 2, needsReady: false },
        { status: 'open', paused: false, closed: false, blocked: '', rank: 3, needsReady: false },
        { status: 'closed', paused: false, closed: false, blocked: '', rank: 4, needsReady: false }
      ),
      ready: fc.constantFrom(0, 2, 9), posted: fc.constantFrom(0, 1, 7), rate: fc.constantFrom(0, 1, 4), title: fc.constantFrom('Alpha', 'Beta', 'Gamma', 'Delta')
    }).map(x => ({ ...x, ready: x.st.needsReady && x.ready === 0 ? 2 : x.ready }))
    fc.assert(fc.property(fc.array(c, { maxLength: 8 }), list => {
      const got = rows(list.map((x, i) => ({ key: `k${i}`, source: 'vyro', title: x.title, status: x.st.status, paused: x.st.paused, closed: x.st.closed, blocked: x.st.blocked, ready: x.ready, posted: x.posted, cpm: { youtube: x.rate } })))
      const want = [...list].sort((a, b) => a.st.rank - b.st.rank || b.ready - a.ready || b.posted - a.posted || b.rate - a.rate || a.title.localeCompare(b.title))
      expect(got.map(r => [r.title, r.ready, r.posted, r.rates[0].usd])).toEqual(want.map(x => [x.title, x.ready, x.posted, x.rate]))
    }), { numRuns: 800 })
  })
})
