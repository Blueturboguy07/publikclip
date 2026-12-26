import * as fc from 'fast-check'
import { describe, expect, it } from 'vitest'
import { accountName } from '../src/desk/accounts'
import { channels, clipRows, postKey, sortRows } from '../src/desk/clips'
import type { RawStatus } from '../src/desk/types'
import { ago, count, fileUrl, junk, overview, row, sub, usd, wantNum } from './make'

const rows = (status: unknown, subs = [] as ReturnType<typeof sub>[], reels = null as ReturnType<typeof overview> | null) =>
  clipRows(status as RawStatus | null, reels, subs, fileUrl)

const id = fc.stringMatching(/^[A-Za-z0-9_-]{11}$/)

describe('AC1', () => {
  it('AC1 the handle the bot sends, else the id', () => {
    fc.assert(fc.property(fc.stringMatching(/^zz_acct_[a-z0-9]{4}$/), fc.option(fc.stringMatching(/^zzhandle[a-z]{4}$/), { nil: undefined }), (a, handle) => {
      const status = { accounts: [{ account: a, handle }] }
      expect(accountName(a, status).replace(/^@/, '')).toBe(handle ?? a)
      expect(accountName(a)).toBe(a)
      expect(accountName(a, null)).toBe(a)
    }))
  })
})

describe('CL1', () => {
  it('CL1 every form of one YouTube video has one key, another video another', () => {
    fc.assert(fc.property(id, id, fc.constantFrom('', '/'), fc.constantFrom('', '?feature=share', '?si=abc'), (a, b, slash, q) => {
      const forms = [
        `https://www.youtube.com/shorts/${a}${slash}${q}`,
        `https://youtube.com/watch?v=${a}`,
        `https://m.youtube.com/watch?v=${a}&t=3`,
        `https://youtu.be/${a}${slash}${q}`
      ]
      expect(new Set(forms.map(postKey)).size).toBe(1)
      expect(postKey(forms[0])).not.toBeNull()
      if (a !== b) expect(postKey(`https://youtu.be/${b}`)).not.toBe(postKey(forms[0]))
    }))
  })
  it('CL1 Instagram reel, reels and p are one post', () => {
    fc.assert(fc.property(id, fc.constantFrom('', '/', '/?igsh=1'), (code, tail) => {
      const forms = ['reel', 'reels', 'p'].map(k => `https://www.instagram.com/${k}/${code}${tail}`)
      expect(new Set(forms.map(postKey)).size).toBe(1)
      expect(postKey(`https://instagram.com/reel/${code}x`)).not.toBe(postKey(forms[0]))
    }))
  })
  it('CL1 elsewhere: host without www or m plus path, query and closing slash ignored', () => {
    const k = postKey('https://example.com/v/1')
    for (const u of ['https://www.example.com/v/1/', 'https://m.example.com/v/1?x=2']) expect(postKey(u)).toBe(k)
    expect(postKey('https://example.com/v/2')).not.toBe(k)
    expect(postKey('https://example.org/v/1')).not.toBe(k)
    expect(postKey(null)).toBeNull()
    expect(postKey(undefined)).toBeNull()
    expect(postKey('')).toBeNull()
  })
  it('CL1 video ids that differ only in case are two videos', () => {
    expect(postKey('https://youtu.be/abcdefghijk')).not.toBe(postKey('https://youtu.be/ABCDEFGHIJK'))
  })
})

describe('CL2', () => {
  it('CL2 one row per post, the bot row wins', () => {
    const ids = fc.uniqueArray(fc.integer({ min: 0, max: 30 }), { maxLength: 12 })
    fc.assert(fc.property(ids, ids, (bot, market) => {
      const url = (n: number) => `https://youtu.be/vidvidvid${String(n).padStart(2, '0')}`
      const posts = bot.map(n => ({ id: n + 1, account: 'a1', platform: 'youtube', title: `bot ${n}`, url: url(n), views: n, submission: 'submitted' }))
      const subs = market.map(n => sub({ id: `s${n}`, post_url: `https://www.youtube.com/shorts/vidvidvid${String(n).padStart(2, '0')}`, campaign_title: `market ${n}` }))
      const out = rows({ posts }, subs)
      expect(out.length).toBe(new Set([...bot, ...market]).size)
      expect(new Set(out.map(r => postKey(r.url))).size).toBe(out.length)
      for (const n of bot) {
        const r = out.find(x => postKey(x.url) === postKey(url(n)))!
        expect([r.title, r.views, r.state]).toEqual([`bot ${n}`, n, 'pending'])
      }
    }))
  })
  it('CL2 a stored clip already posted is not listed again', () => {
    const out = rows({
      posts: [{ id: 1, account: 'a1', clip_id: 'k1', url: 'https://youtu.be/aaaaaaaaaaa' }],
      stored_clips: [{ clip_id: 'k1', title: 'again', state: 'ready' }, { clip_id: 'k2', title: 'still waiting', state: 'held', why: 'on hold' }]
    })
    expect(out).toHaveLength(2)
    expect(out.map(r => r.title)).not.toContain('again')
    const held = out.find(r => r.title === 'still waiting')!
    expect([held.state, held.reason, held.views, held.estimate]).toEqual(['held', 'On hold', null, null])
  })
  it('CL2 a clip rendered here that matches nothing is made, not posted', () => {
    const reels = overview({ clip_library: [{ job_id: 'j9', clip_index: 2, summary: 'local only', duration: 20, reels_score: null, thumb: null, linked: false }] })
    const out = rows(null, [], reels)
    expect(out).toHaveLength(1)
    expect(out[0].state).toBe('made')
    expect([out[0].views, out[0].net, out[0].estimate, out[0].postedAt]).toEqual([null, null, null, null])
  })
  it('CL2 a rendered clip the bot already posted is not listed twice', () => {
    const reels = overview({ clip_library: [{ job_id: 'j9', clip_index: 2, summary: 'x', duration: 20, reels_score: null, thumb: null, linked: false }] })
    expect(rows({ posts: [{ id: 1, account: 'a1', job_id: 'j9', clip_index: 2, url: 'https://youtu.be/aaaaaaaaaaa' }] }, [], reels)).toHaveLength(1)
  })
})

const botPost = { id: 1, account: 'a1', platform: 'youtube', url: 'https://youtu.be/AAAAAAAAAA1' }

describe('CL3', () => {
  it('CL3 nothing from a submission is a number before it was read', () => {
    fc.assert(fc.property(count, count, usd, usd, usd, (mv, vtm, gross, net, paid) => {
      const s = sub({ marketplace_views: mv, views_to_min: vtm, accrued_gross_usd: gross, accrued_net_usd: net, paid_usd: paid, last_synced_at: '' })
      for (const r of [rows(null, [s])[0], rows({ posts: [botPost] }, [s])[0]]) {
        expect([r.views, r.marketViews, r.net, r.need, r.estimate]).toEqual([null, null, null, null, null])
      }
    }))
  })
  it('CL3 after a read the figures show, zero included', () => {
    fc.assert(fc.property(count, usd, (mv, net) => {
      const r = rows(null, [sub({ cr_status: 'approved', marketplace_views: mv, accrued_net_usd: net, last_synced_at: ago(5) })])[0]
      expect(r.marketViews).toBe(mv)
      expect(r.net).toBe(net)
    }))
  })
  it('CL3 a missing threshold is marketplace views plus views still needed, only when some are needed', () => {
    fc.assert(fc.property(count, fc.integer({ min: 0, max: 100_000 }), fc.boolean(), (mv, vtm, botKnows) => {
      const s = sub({ marketplace_views: mv, views_to_min: vtm, last_synced_at: ago(5) })
      const r = rows({ posts: [{ ...botPost, need: botKnows ? 777 : null }] }, [s])[0]
      expect(r.need).toBe(botKnows ? 777 : vtm > 0 ? mv + vtm : null)
    }))
  })
})

describe('CL4', () => {
  it('CL4 the submission state fills in only when the bot has none', () => {
    const cr = fc.constantFrom('approved', 'paid', 'pending', 'rejected', 'missing', 'weird', '')
    const bot = fc.constantFrom(
      { submission: 'paid', want: 'paid' }, { submission: 'submitted', want: 'pending' }, { submission: 'rejected', want: 'rejected' },
      { submission: 'not needed', want: 'no_campaign' }, { submission: 'approved', want: 'approved' },
      { submission: 'queued', want: null }, { submission: 'none', want: null }
    )
    fc.assert(fc.property(cr, bot, (c, b) => {
      const own = ['approved', 'paid', 'pending', 'rejected'].includes(c) ? c : 'unknown'
      const s = sub({ cr_status: c, last_synced_at: ago(5) })
      expect(rows(null, [s])[0].state).toBe(own)
      const merged = rows({ posts: [{ ...botPost, submission: b.submission, campaign: 'Made Up Show' }] }, [s])[0].state
      if (b.want) expect(merged).toBe(b.want)
      else if (own !== 'unknown') expect(merged).toBe(own)
      else expect(['unknown', 'not_submitted']).toContain(merged)
    }), { numRuns: 600 })
  })
})

describe('CL5', () => {
  it('CL5 account views are the bot total or unknown, never a sum of rows', () => {
    fc.assert(fc.property(fc.array(count, { minLength: 1, maxLength: 8 }), junk, junk, junk, fc.boolean(), (views, total, read, posts, sent) => {
      const list = views.map((v, i) => row({ id: `p${i}`, account: 'a1', views: v }))
      const status = (sent ? { accounts: [{ account: 'a1', views: total, views_read: read, posts }] } : {}) as RawStatus
      const ch = channels(list, status)
      expect(ch.map(c => c.id)).toEqual(['a1'])
      expect(ch[0].views).toEqual(sent ? { total: wantNum(total), read: wantNum(read), posts: wantNum(posts) } : { total: null, read: null, posts: null })
      expect(channels(list, null)[0].views.total).toBeNull()
    }))
  })
})

describe('CL6', () => {
  it('CL6 sorting keeps every row unchanged, orders it, unknown last', () => {
    const one = fc.record({ views: fc.option(count, { nil: null }), age: fc.option(fc.integer({ min: 0, max: 100_000 }), { nil: null }) })
    fc.assert(fc.property(fc.array(one, { maxLength: 15 }), fc.constantFrom('new' as const, 'views' as const), (items, order) => {
      const list = items.map((it, i) => row({ id: `p${i}`, views: it.views, postedAt: it.age === null ? null : ago(it.age) }))
      const before = JSON.stringify(list)
      const out = sortRows(list, order)
      expect(JSON.stringify([...out].sort((a, b) => Number(a.id.slice(1)) - Number(b.id.slice(1))))).toBe(before)
      const keys = out.map(r => (order === 'views' ? r.views : r.postedAt === null ? null : Date.parse(r.postedAt)))
      const known = keys.filter((k): k is number => k !== null)
      expect(keys.slice(0, known.length)).toEqual([...known].sort((a, b) => b - a))
    }), { numRuns: 800 })
  })
})
