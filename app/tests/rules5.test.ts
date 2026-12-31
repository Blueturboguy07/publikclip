// The rules as changed with c7df44a: OP5, OP16, OP20, CL11, CA14, RE6. Expected values are worked out from the rule texts.
import * as fc from 'fast-check'
import { describe, expect, it } from 'vitest'
import { cutOff } from '../src/desk/campaigns'
import { clipRows } from '../src/desk/clips'
import { isShort, toPost } from '../src/desk/model'
import type { RawPost, RawStatus } from '../src/desk/types'
import { fileUrl, row } from './make'

const post = (o: Record<string, unknown>) => toPost(o as RawPost, {} as RawStatus, 0)
const anyCase = (...w: string[]) => fc.oneof(...w.map(s => fc.constantFrom(s, s.toUpperCase(), s[0].toUpperCase() + s.slice(1))))
const words = fc.array(fc.constantFrom('upload', 'box', 'gone', 'Made-up', 'error', 'step', 'failed'), { minLength: 1, maxLength: 4 }).map(w => w.join(' '))

describe('OP5 gave up', () => {
  it('OP5 an expired submission is not submitted, with its reason from submission_ref', () => {
    const ref = fc.oneof(
      words.map(w => [`older than ${w}`, 'Not submitted in time'] as const),
      words.map(w => [`required sound missing${w}`, 'Wants a set sound on the clip'] as const),
      words.map(w => [`zq ${w}`, null] as const),
      fc.constantFrom([undefined, null] as const, [null, null] as const, ['', null] as const, ['is older than 3 days', null] as const)
    )
    fc.assert(fc.property(ref, anyCase('expired'), fc.constantFrom('posted', undefined), fc.constantFrom('warm-up', 'Made Up Show', undefined),
      ([sent, want], own, status, campaign) => {
        const p = post({ submission: own, submission_ref: sent, status, campaign, error: 'zq leftover error' })
        expect([p.state, p.reason]).toEqual(['not_submitted', want])
      }))
  })
})

describe('OP16', () => {
  const plain = fc.oneof(
    fc.constant(['blocked: login_required', 'The account was signed out'] as const),
    fc.constant(['blocked: challenge', 'The platform asked for a security check'] as const),
    words.map(w => [`step failed: ${w}`, 'The upload page did not work as expected'] as const),
    fc.tuple(fc.constantFrom('TimeoutError', 'TypeError', 'Error', 'TargetClosedError'), words).map(([n, w]) => [`${n}: ${w}`, 'The upload page did not work as expected'] as const),
    words.map(w => [`zq ${w}`, `zq ${w}`] as const),
    words.map(w => [`The step failed for ${w}`, `The step failed for ${w}`] as const),
    fc.constant(['blocked: something else', 'blocked: something else'] as const)
  )
  const failed = anyCase('failed', 'failed_safe')

  it('OP16 failed and failed_safe are a failed post whatever the submission says', () => {
    fc.assert(fc.property(failed, fc.constantFrom('paid', 'approved', 'submitted', 'rejected', 'expired', 'none', null), (status, submission) => {
      expect(post({ status, submission }).state).toBe('failed')
    }))
  })
  it('OP16 a failed post says its error in plain words and keeps the sent text apart', () => {
    fc.assert(fc.property(failed, plain, (status, [error, want]) => {
      const p = post({ status, error })
      expect(p.reason).toBe(want)
      expect(p.raw).toBe(want === error ? null : error)
    }))
  })
  it('OP16 a rejection note stands before the error', () => {
    fc.assert(fc.property(failed, plain, (status, [error]) => {
      expect(post({ status, error, rejection_note: 'zq the note' }).reason).toBe('zq the note')
    }))
  })
  it('OP16 the plain words are for failed posts only: lost and unconfirmed say the error as sent', () => {
    fc.assert(fc.property(anyCase('lost', 'unknown'), plain, (status, [error]) => {
      const p = post({ status, error })
      expect([p.reason, p.raw]).toEqual([error, null])
    }))
  })
})

describe('OP20', () => {
  const state = fc.constantFrom('pending', 'approved', 'paid', 'rejected', 'not_submitted', 'posting', 'failed', 'unknown', 'no_campaign', 'held', 'ready') as fc.Arbitrary<never>
  const n = fc.option(fc.integer({ min: 0, max: 20 }), { nil: null })
  it('OP20 short if and only if no warm-up, pending or approved, both known and views below need', () => {
    fc.assert(fc.property(state, fc.boolean(), n, n, (s: string, warmup, views, need) => {
      const want = !warmup && (s === 'pending' || s === 'approved') && views !== null && need !== null && views < need
      expect(isShort(row({ state: s as never, warmup, views, need }))).toBe(want)
    }), { numRuns: 2000 })
  })
})

describe('CL11', () => {
  const accounts = [{ account: 'zz_one', platform: 'youtube', handle: 'madeupname' }]
  const why = (sent: string | null | undefined) =>
    clipRows({ accounts, stored_clips: [{ clip_id: 'k', state: 'held', why: sent }] } as RawStatus, null, [], fileUrl)[0].reason

  it('CL11 the leading words go, a named id becomes its name as a whole word only, a capital first', () => {
    // [as sent, as drawn]
    const word = fc.constantFrom(['waits', 'waits'], ['zz_one', 'madeupname'], ['zz_one2', 'zz_one2'], ['xzz_one', 'xzz_one'], ['turn', 'turn'], ['rule', 'rule'], ['hand-made,', 'hand-made,'])
    const body = fc.array(word, { minLength: 1, maxLength: 5 }).map(w => [['for', ...w.map(x => x[0])].join(' '), ['for', ...w.map(x => x[1])].join(' ')])
    fc.assert(fc.property(fc.constantFrom('', 'Held by hand: '), fc.constantFrom('', 'hand-made, ', 'rule: '), body, (first, second, [sent, drawn]) => {
      expect(why(first + second + sent)).toBe(`F${drawn.slice(1)}`)
    }))
  })
  it('CL11 an account id at the start is replaced and gets the capital', () => {
    expect(why('Held by hand: zz_one posted twice')).toBe('Madeupname posted twice')
  })
  it('CL11 "Held by hand." alone is no reason written down, no why is no reason', () => {
    expect(why('Held by hand.')).toBe('No reason written down')
    for (const none of [null, undefined, '']) expect(why(none)).toBeNull()
  })
})

describe('CA14', () => {
  it('CA14 both numbers if and only if the known sum of live campaigns is larger than the number sent', () => {
    const live = fc.array(fc.integer({ min: 0, max: 60 }), { minLength: 1, maxLength: 3 })
    fc.assert(fc.property(live, fc.integer({ min: 0, max: 40 }), (counts, sent) => {
      const sources = Object.fromEntries(counts.map((n, i) => [`s${i}`, { live: n }]))
      const campaigns = Array.from({ length: sent }, (_, i) => ({ title: `C${i}` }))
      const sum = counts.reduce((a, b) => a + b, 0)
      expect(cutOff({ campaigns, sources } as RawStatus)).toEqual(sum > sent ? { sent, live: sum, exact: true } : null)
    }), { numRuns: 1000 })
  })
  it('CA14 nothing is said when the sum is not known', () => {
    for (const sources of [undefined, null, {}, { vyro: {} }, { vyro: { live: null } }, { vyro: null }]) {
      expect(cutOff({ campaigns: [{ title: 'A' }], sources } as RawStatus)).toBeNull()
    }
  })
})
