// Gaps that the mutation run on bef2ab7 showed: CL3 and OS10. Expected values are worked out from the rule texts.
import * as fc from 'fast-check'
import { describe, expect, it } from 'vitest'
import { clipRows } from '../src/desk/clips'
import { videoId } from '../src/desk/model'
import type { RawStatus } from '../src/desk/types'
import { fileUrl, sub, usd } from './make'

describe('CL3 never read', () => {
  it('CL3 no money, views or need of a submission before it was read, whatever its state says', () => {
    const state = fc.constantFrom('approved', 'paid', 'pending', 'rejected')
    fc.assert(fc.property(state, usd, fc.integer({ min: 1, max: 9999 }), fc.boolean(), (cr_status, money, views, atBot) => {
      const url = 'https://youtu.be/aaaaaaaaaaa'
      const status = { posts: atBot ? [{ id: 1, account: 'a1', url }] : [] } as RawStatus
      const s = sub({ post_url: url, cr_status, accrued_net_usd: money, paid_usd: money, marketplace_views: views, views_to_min: views, last_synced_at: '' })
      const out = clipRows(status, null, [s], fileUrl)
      expect(out).toHaveLength(1)
      const [r] = out
      expect([r.net, r.paid, r.marketViews, r.need]).toEqual([null, null, null, null])
    }))
  })
})

describe('OS10 the characters of an id', () => {
  it('OS10 eleven characters are an id only when each is a letter, a digit, "_" or "-"', () => {
    const good = fc.stringMatching(/^[A-Za-z0-9_-]{10}$/)
    const bad = fc.constantFrom('.', '!', '~', '*', '$', ':', '@', ',')
    const form = fc.constantFrom('https://youtu.be/', 'https://www.youtube.com/shorts/', 'https://www.youtube.com/watch?v=')
    fc.assert(fc.property(good, bad, fc.integer({ min: 0, max: 10 }), form, (rest, b, at, start) => {
      expect(videoId(start + rest.slice(0, at) + b + rest.slice(at))).toBeNull()
      expect(videoId(start + rest + 'z')).toBe(rest + 'z')
    }))
  })
})
