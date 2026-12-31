import * as fc from 'fast-check'
import { describe, expect, it } from 'vitest'
import { lessons, references, viewsBy } from '../src/desk/learn'
import type { RawStatus } from '../src/desk/types'
import { count, row, suggestion, usd } from './make'

const status = (research: unknown) => ({ research }) as RawStatus

describe('RE1', () => {
  it('RE1 only research.learned, and unknown when it is absent', () => {
    for (const s of [null, {}, status({}), status({ references: [] })]) expect(lessons(s as RawStatus | null)).toBeNull()
    expect(lessons(status({ learned: [] }))).toEqual([])
  })
  it('RE1 a group without a count above 0 is left out', () => {
    const arm = fc.record({ dimension: fc.constantFrom('caption_preset'), n: fc.constantFrom<unknown>(undefined, null, 0, -2, '5', 1, 2, 3, 40), value_mean_usd: usd })
    fc.assert(fc.property(fc.array(arm, { maxLength: 10 }), arms => {
      const learned = arms.map((a, i) => ({ ...a, arm: `g${i}` }))
      const got = (lessons(status({ learned })) ?? []).flatMap(l => l.arms)
      const want = learned.filter(a => typeof a.n === 'number' && a.n > 0)
      expect(got.map(a => a.name.toLowerCase()).sort()).toEqual(want.map(a => a.arm).sort())
      for (const a of got) expect(a.n).toBe(want.find(w => w.arm === a.name.toLowerCase())!.n)
    }))
  })
})

// The docs name the four lessons "hook, length, caption style and hour" but not the values of `dimension`.
// `caption_preset` is one the app accepts, found by trying names from outside.
describe('RE2', () => {
  it('RE2 below 5 is too few and stands after all groups with enough', () => {
    const arm = fc.record({ n: fc.integer({ min: 1, max: 9 }), views_mean: count })
    fc.assert(fc.property(fc.array(arm, { minLength: 1, maxLength: 10 }), arms => {
      const [l] = lessons(status({ learned: arms.map((a, i) => ({ ...a, arm: `g${i}`, dimension: 'caption_preset' })) }))!
      expect(l.arms).toHaveLength(arms.length)
      for (const a of l.arms) expect(a.enough).toBe(a.n >= 5)
      const flags = l.arms.map(a => a.enough)
      expect(flags).toEqual([...flags].sort((a, b) => Number(b) - Number(a)))
    }))
  })
})

describe('RE3', () => {
  it('RE3 typical views is the median of the known view counts', () => {
    const p = fc.record({ g: fc.constantFrom('A', 'B', null), views: fc.option(count, { nil: null }) })
    fc.assert(fc.property(fc.array(p, { maxLength: 20 }), items => {
      const posts = items.map((it, i) => row({ id: `p${i}`, campaign: it.g, views: it.views }))
      const got = viewsBy('camp', 'Typical views', posts, x => x.campaign).arms
      const want = ['A', 'B'].flatMap(g => {
        const v = items.filter(i => i.g === g && i.views !== null).map(i => i.views!).sort((a, b) => a - b)
        if (!v.length) return []
        const mid = Math.floor(v.length / 2)
        return [{ name: g, n: v.length, value: v.length % 2 ? v[mid] : (v[mid - 1] + v[mid]) / 2 }]
      })
      expect(got.map(a => ({ name: a.name, n: a.n, value: a.value })).sort((a, b) => a.name.localeCompare(b.name))).toEqual(want)
      for (const a of got) expect(a.enough).toBe(a.n >= 5)
    }), { numRuns: 800 })
  })
})

describe('RE4', () => {
  it('RE4 one row per address without dismissed or expired, best first, unknown last', () => {
    const ref = fc.record({
      addr: fc.integer({ min: 0, max: 6 }), status: fc.constantFrom('new', 'queued', 'used', 'dismissed', 'expired'),
      perf: fc.option(fc.integer({ min: 0, max: 50 }), { nil: undefined }), views: fc.option(count, { nil: undefined })
    })
    fc.assert(fc.property(fc.uniqueArray(ref, { maxLength: 7, selector: r => r.addr }), items => {
      const list = items.map(r => ({ url: `https://youtu.be/refrefref0${r.addr}`, title: `t${r.addr}`, status: r.status, metrics: { perf: r.perf, views: r.views } }))
      const got = references(status({ references: [...list, ...list] }), [])
      const live = items.filter(r => r.status !== 'dismissed' && r.status !== 'expired')
      const rank = (v: number | null | undefined) => v ?? -1
      const want = [...live].sort((a, b) => rank(b.perf) - rank(a.perf) || rank(b.views) - rank(a.views))
      expect(got.map(g => [g.perf, g.views])).toEqual(want.map(w => [w.perf ?? null, w.views ?? null]))
      expect(new Set(got.map(g => g.url)).size).toBe(got.length)
    }), { numRuns: 800 })
  })
  it('RE4 the bot and this app naming one address give one row', () => {
    const url = 'https://www.youtube.com/shorts/REFREFREF01'
    const got = references(status({ references: [{ url, title: 'from bot', status: 'new', metrics: {} }] }), [suggestion({ url })])
    expect(got).toHaveLength(1)
    expect(got[0].views).toBeNull()
  })
  it('RE4 the app list alone, dismissed left out', () => {
    const got = references(null, [suggestion({ id: 'r1' }), suggestion({ id: 'r2', url: 'https://youtu.be/otherother1', status: 'dismissed' })])
    expect(got).toHaveLength(1)
  })
})
