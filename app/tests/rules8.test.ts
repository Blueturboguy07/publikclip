// OP23 (5b88cc3): lines of `errors` about unreadable data, as entries of the list of OP11. Expected values are from the rule text.
import * as fc from 'fast-check'
import { describe, expect, it } from 'vitest'
import { clipRows, isPosted } from '../src/desk/clips'
import { changeWords } from '../src/desk/learn'
import { toDesk } from '../src/desk/model'
import type { RawStatus } from '../src/desk/types'
import { NOW, ago, fileUrl, sub } from './make'

const desk = (o: object) => toDesk({ time: ago(1), loop: { alive: true }, paused: false, muted: [], blocks: [], ...o } as RawStatus, NOW)

const TABLES: Record<string, { one: string; many: string; next: string | null; nextOne: string | null }> = {
  metrics: { one: 'view count', many: 'view counts', next: 'The views shown here leave them out.', nextOne: null },
  campaigns: { one: 'campaign', many: 'campaigns', next: 'They are missing from this app until the bot can read them again.', nextOne: null },
  submissions: { one: 'payout', many: 'payouts', next: 'Paid out may be higher than shown here.', nextOne: 'Paid out may be higher than shown here.' }
}
const GENERIC = { title: "Some of the bot's data could not be read", next: 'Some figures here may be incomplete.' }

const known = fc.record({ table: fc.constantFrom(...Object.keys(TABLES)), n: fc.oneof(fc.constant(1), fc.integer({ min: 2, max: 900 })) })
  .map(({ table, n }) => ({ line: `unreadable data: ${table}: ${n} rows (ids 7, 9)`, title: `${n} ${n === 1 ? TABLES[table].one : TABLES[table].many} could not be read`, next: n === 1 ? TABLES[table].nextOne : TABLES[table].next }))
const unknown = fc.oneof(
  fc.constantFrom('posts: 3 rows', 'metrics: 0 rows', 'metrics: -2 rows', 'metrics: 1.5 rows', 'metrics: many rows', 'campaigns: rows', 'metrics', '', 'zq: 4 rows', 'constructor: 2 rows', '__proto__: 2 rows', 'toString: 1 rows'),
  fc.stringMatching(/^[zqxj ]{0,20}$/)
).map(s => ({ line: `unreadable data: ${s}`, title: GENERIC.title, next: GENERIC.next as string | null }))
const entry = fc.oneof(known, unknown)

describe('OP23', () => {
  it('OP23 one entry per line, last in the list, in the order sent, by table and number; the line is kept aside', () => {
    fc.assert(fc.property(fc.array(entry, { maxLength: 6 }), list => {
      const stop = { blocks: [{ account: 'zz_a', kind: 'captcha' }] }
      const before = desk(stop).needs
      const needs = desk({ ...stop, errors: list.map(e => e.line) }).needs
      expect(needs.slice(0, before.length).map(n => n.title)).toEqual(before.map(n => n.title))
      const added = needs.slice(before.length)
      expect(added.map(n => n.title)).toEqual(list.map(e => e.title))
      added.forEach((n, i) => {
        if (list[i].next !== null) expect(n.next).toContain(list[i].next!)
        expect([null, 'Nothing for you to do']).toContain(n.act)
        expect(n.raw).toBe(list[i].line.trim())
        expect(`${n.title} ${n.next}`).not.toMatch(/ids 7|unreadable data/)
      })
    }), { numRuns: 800 })
  })
  it('OP23 no list, members that are no text, and other texts add no entry to "Needs you"', () => {
    const member = fc.constantFrom<unknown>(null, 5, {}, ['unreadable data: metrics: 2'], true, 'zq other fault', ' the unreadable data: metrics: 2', 'Unreadable thing')
    fc.assert(fc.property(fc.oneof(fc.array(member, { maxLength: 6 }), fc.constantFrom<unknown>(undefined, null, 'unreadable data: metrics: 2', 7, { a: 'unreadable data: x' })), errors => {
      const base = desk({}).needs
      expect(desk({ errors }).needs.map(n => n.title)).toEqual(base.map(n => n.title))
    }), { numRuns: 600 })
  })
})

describe('four mutants that survived the run over a1f1d99', () => {
  it('OP22 a hand-in of this app never gives an unpaid post a campaign', () => {
    const url = 'https://youtu.be/madeupvid01'
    const subs = [sub({ post_url: url, campaign_title: 'Made Up Show' })]
    const one = (unpaid: boolean) => clipRows({ posts: [{ id: 1, url, submission: 'none', unpaid }] } as RawStatus, null, subs, fileUrl).map(r => r.campaign)
    expect(one(true)).toEqual([null])
    expect(one(false)).toEqual(['Made Up Show'])
  })
  it('CL12 a clip that waits, or is held, is not counted as posted', () => {
    for (const why_code of ['waits_for_slot', 'needs_check']) {
      const [r] = clipRows({ stored_clips: [{ clip_id: 'k', state: 'held', why_code }] } as RawStatus, null, [], fileUrl)
      expect(isPosted(r)).toBe(false)
    }
  })
  it('RE6 k is the last "k posts)." of the line, no other count in it', () => {
    fc.assert(fc.property(fc.integer({ min: 1, max: 99 }), fc.integer({ min: 100, max: 900 }), (k, other) => {
      const say = (line: string) => changeWords({ line, dimension: 'caption_preset' }).n
      expect(say(`caption style mix (best bold: 40% of ${other} posts, ${k} posts).`)).toBe(k)
      expect(say(`caption style mix (best bold: 40% of ${other} posts so far)`)).toBeNull()
    }))
  })
})
