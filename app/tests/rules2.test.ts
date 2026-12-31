// Rules added after the first round (OP13 to OP18, AC1, CL7, CL8, CA1, CA4, CA9 to CA12, RE1). Made-up data only.
import * as fc from 'fast-check'
import { describe, expect, it } from 'vitest'
import { accountName } from '../src/desk/accounts'
import { campaignRows } from '../src/desk/campaigns'
import { clipRows, isPosted } from '../src/desk/clips'
import { lessons } from '../src/desk/learn'
import { clipName, partWords, postEstimate, toDesk, toPost } from '../src/desk/model'
import type { RawPost, RawStatus } from '../src/desk/types'
import { NOW, ago, campaign, count, fileUrl, junk, usd, wantNum } from './make'

const status = (s: unknown) => s as RawStatus
const desk = (s: object) => toDesk(status({ time: ago(2), loop: { alive: true }, paused: false, blocks: [], muted: [], ...s }), NOW)
const post = (o: object = {}) => o as RawPost
const rows = (s: object, app: ReturnType<typeof campaign>[] = []) => campaignRows(status(s), app, NOW)
const DAY = 1440

describe('OP3', () => {
  it('OP3 posts the bot dropped count as left out; the bot\'s own payable total is never used', () => {
    fc.assert(fc.property(fc.array(usd, { minLength: 1, maxLength: 6 }), fc.integer({ min: 0, max: 500 }), usd, (ests, omitted, total) => {
      const posts = ests.map((est, i) => ({ id: i, submission: 'submitted', views: 10, need: 5, est_usd: est }))
      const m = desk({ posts, posts_omitted: omitted, earnings: { est_payable_usd: total + 7777, est_usd: total + 8888 } }).money
      expect(Math.round(m.estimate! * 100)).toBe(ests.reduce((a, e) => a + Math.round(e * 100), 0))
      expect(m.estimateLeftOut).toBe(omitted)
    }))
  })
})

describe('OP12', () => {
  it('OP12 the payable figure of the bot is the estimate when it is sent, null as unknown', () => {
    fc.assert(fc.property(fc.constantFrom('submitted', 'approved', 'rejected', 'paid'), count, junk.filter(v => v !== undefined), usd, (own, views, payable, est) => {
      const got = postEstimate(post({ submission: own, views, need: 1_000_000_000, est_usd: est, est_payable_usd: payable }))
      expect(got).toBe(own === 'submitted' ? wantNum(payable) : null)
    }), { numRuns: 800 })
  })
})

describe('OP13', () => {
  it('OP13 by campaign_key when the post has one, else by title, and only when exactly one matches', () => {
    const camp = fc.record({ key: fc.constantFrom('k1', 'k2', 'k3'), title: fc.constantFrom('T', 'U'), cpm: fc.record({ youtube: usd }) })
    fc.assert(fc.property(fc.array(camp, { maxLength: 4 }), fc.constantFrom('k1', 'k2', undefined), (campaigns, key) => {
      const hits = campaigns.filter(c => (key ? c.key === key : c.title === 'T'))
      const got = toPost(post({ campaign: 'T', campaign_key: key, platform: 'youtube' }), status({ campaigns }), 0).rate
      expect(got).toBe(hits.length === 1 ? hits[0].cpm.youtube : null)
    }), { numRuns: 800 })
  })
})

const warmName = fc.constantFrom('warm-up', 'warm-up: Some Person', 'warm-up: Another One')
const plainName = fc.constantFrom('Made Up Show', 'warm-ups of the stars', 'my warm-up', 'warm-upper')

describe('OP15', () => {
  it('OP15 a warm-up post has no campaign and no estimate; other names are campaigns', () => {
    fc.assert(fc.property(fc.oneof(warmName, plainName), fc.boolean(), fc.constantFrom('submitted', 'none', 'not needed'), (camp, flag, own) => {
      const warm = flag || camp === 'warm-up' || camp.startsWith('warm-up: ')
      const p = toPost(post({ campaign: camp, warmup: flag, submission: own, views: 100, need: 1, est_usd: 5 }), {}, 0)
      expect(p.campaign).toBe(warm ? null : camp)
      if (warm && own !== 'submitted') expect([p.state, p.estimate]).toEqual(['warmup', null])
    }), { numRuns: 500 })
  })
  it('OP15 a warm-up post that says submitted still has no estimate', () => {
    expect(toPost(post({ campaign: 'warm-up: Some Person', submission: 'submitted', views: 100, need: 1, est_usd: 5 }), {}, 0).estimate).toBeNull()
  })
  it('OP15 what stands behind the colon is never a campaign, on a stored clip either', () => {
    fc.assert(fc.property(warmName, camp => {
      const [r] = clipRows(status({ stored_clips: [{ clip_id: 'c', state: 'ready', campaign: camp, campaign_key: 'k' }] }), null, [], fileUrl)
      expect([r.campaign, r.campaignKey]).toEqual([null, null])
    }))
  })
})

describe('OP16', () => {
  it('OP16 delivery states, a known submission state wins except for failed, error is the reason', () => {
    const word = { pending: 'posting', unknown: 'unconfirmed', lost: 'lost', failed: 'failed' } as const
    fc.assert(fc.property(
      fc.constantFrom('pending', 'unknown', 'lost', 'failed'), fc.constantFrom(undefined, 'submitted', 'approved', 'rejected', 'paid'),
      fc.constantFrom(undefined, 'Made-up note'), (st, own, note) => {
        const p = toPost(post({ status: st, submission: own, rejection_note: note, error: 'Made-up error' }), {}, 0)
        const want = st === 'failed' || !own ? word[st] : own === 'submitted' ? 'pending' : own
        expect(p.state).toBe(want)
        if (note) expect(p.reason).toBe(note)
        else if (p.state === 'failed' || p.state === 'lost' || p.state === 'unconfirmed') expect(p.reason).toBe('Made-up error')
      }), { numRuns: 500 })
  })
})

describe('OP17', () => {
  it('OP17 "n of m posts read" exactly when both are known and n is below m', () => {
    // a count arrives as JSON from a whole number, so there is no minus zero
    const n = fc.oneof(junk, fc.integer({ min: 0, max: 30 })).map(v => (Object.is(v, -0) ? 0 : v))
    fc.assert(fc.property(n, n, (posts, read) => {
      const m = desk({ money: { approved_posts: posts, approved_posts_read: read, pending_posts: posts, pending_posts_read: read } }).money
      const p = wantNum(posts), r = wantNum(read)
      const want = p !== null && r !== null && r < p
      for (const cover of [m.approvedOf, m.pendingOf]) {
        const got = partWords(cover)
        if (!want) expect(got).toBeNull()
        else if (Number.isInteger(r) && Number.isInteger(p) && p < 1000) expect(got).toBe(`${r} of ${p} ${p === 1 ? 'post' : 'posts'} read`)
        else expect(got).toMatch(/ of .* posts? read$/)
      }
    }), { numRuns: 1000 })
  })
})

describe('OP18', () => {
  it('OP18 ready clips come from the list when it is complete, else from the bot\'s count', () => {
    const clip = fc.record({ state: fc.constantFrom('ready', 'held', 'blocked') })
    fc.assert(fc.property(fc.option(fc.array(clip, { maxLength: 8 }), { nil: undefined }), fc.constantFrom(undefined, 0, 3), junk, (list, omitted, ready) => {
      const d = desk({ stored_clips: list, stored_clips_omitted: omitted, clips: { ready } })
      expect(d.clips.ready).toBe(list && !omitted ? list.filter(c => c.state === 'ready').length : wantNum(ready))
    }), { numRuns: 500 })
  })
})

describe('OP9', () => {
  it('OP9 a failed try is not drawn in a row, its account still is', () => {
    const d = desk({ posts: [{ id: 1, account: 'a', status: 'failed' }, { id: 2, account: 'b', submission: 'submitted' }] })
    expect(d.lanes.map(l => [l.account, l.posts.length])).toEqual([['a', 0], ['b', 1]])
  })
})

describe('AC1', () => {
  it('AC1 an Instagram handle has exactly one leading @, another platform none, else the id', () => {
    fc.assert(fc.property(fc.constantFrom('instagram', 'youtube', 'tiktok'), fc.stringMatching(/^[a-z]{3,9}$/), fc.boolean(), fc.boolean(), (platform, name, at, sent) => {
      const s = status({ accounts: sent ? [{ account: 'zz_id', platform, handle: (at ? '@' : '') + name }] : [] })
      expect(accountName('zz_id', s)).toBe(!sent ? 'zz_id' : platform === 'instagram' ? `@${name}` : name)
    }))
  })
  it('AC1 uses the handle the bot sends, including a multi-word channel name, with no built-in private table', () => {
    expect(accountName('zz_gaming', status({ accounts: [{ account: 'zz_gaming', platform: 'youtube', handle: 'Quorble Clip Lab' }] }))).toBe('Quorble Clip Lab')
  })
})

describe('CL7', () => {
  it('CL7 title, else campaign, else account and time, never "Untitled"', () => {
    const maybe = (v: string) => fc.constantFrom(v, null)
    fc.assert(fc.property(maybe('A title'), maybe('A campaign'), fc.constantFrom('Some Channel', ''), fc.constantFrom(ago(100), null, 'nonsense'), (title, camp, account, postedAt) => {
      const got = clipName({ title, campaign: camp, platform: 'youtube', postedAt }, account, NOW)
      expect(got).not.toMatch(/untitled/i)
      if (title ?? camp) expect(got).toBe(title ?? camp)
      else {
        if (account) expect(got).toContain(account)
        if (postedAt && postedAt !== 'nonsense') expect(got).toMatch(/\d\d:\d\d/)
        expect(got.trim()).not.toBe('')
        expect(got).not.toMatch(/Invalid|NaN|unknown time/)
      }
    }))
  })
})

describe('CL8', () => {
  it('CL8 a failed try is a row only when nothing else stands for its clip', () => {
    // newest first, as the bot lists posts
    const one = fc.record({ clip: fc.constantFrom('c1', 'c2', 'c3', undefined), failed: fc.boolean() })
    fc.assert(fc.property(fc.array(one, { maxLength: 7 }), fc.subarray(['c1', 'c2', 'c3']), (tries, stored) => {
      const posts = tries.map((t, i) => ({ id: i, account: 'a', clip_id: t.clip, status: t.failed ? 'failed' : 'posted', submission: 'submitted', posted_at: ago(10 * (i + 1)) }))
      const got = clipRows(status({ posts, stored_clips: stored.map(c => ({ clip_id: c, state: 'ready' })) }), null, [], fileUrl)
      const want = tries.flatMap((t, i) => {
        if (!t.failed || !t.clip) return [String(i)]
        const other = tries.some((x, j) => j !== i && x.clip === t.clip && !x.failed)
        const later = tries.slice(0, i).some(x => x.clip === t.clip)
        return other || later || stored.includes(t.clip) ? [] : [String(i)]
      })
      expect(got.filter(r => !r.id.startsWith('clip:')).map(r => r.id)).toEqual(want)
      for (const r of got) if (r.state === 'failed') expect(isPosted(r)).toBe(false)
    }), { numRuns: 1500 })
  })
})

describe('CA1', () => {
  it('CA1 joined by page address when it is there once on each side, though the titles differ', () => {
    fc.assert(fc.property(fc.integer({ min: 1, max: 2 }), fc.integer({ min: 1, max: 2 }), (b, a) => {
      const bot = Array.from({ length: b }, (_, i) => ({ key: `k${i}`, title: `Bot ${i}`, source: 'vyro', url: 'https://example.com/page' }))
      const app = Array.from({ length: a }, (_, i) => campaign({ id: `x${i}`, title: `App ${i}`, url: 'https://www.example.com/page/' }))
      expect(rows({ campaigns: bot }, app)).toHaveLength(b === 1 && a === 1 ? 1 : a + b)
    }))
  })
})

const made = fc.record({
  status: fc.constantFrom('joined', 'open', 'paused', 'gated', 'closed', 'ended', 'expired', 'full', 'done', undefined),
  closed: fc.constantFrom(true, false, undefined),
  paused: fc.constantFrom(true, false, undefined),
  blocked: fc.constantFrom('', 'zz_some_code'),
  footage: fc.constantFrom(undefined, 'used up'),
  ready: fc.constantFrom(0, 4),
  postedDays: fc.constantFrom<number | null>(null, 1, 2.9, 3.1, 40),
  failedTry: fc.boolean(),
  accounts: fc.option(fc.array(fc.record({ blocked: fc.constantFrom('', 'zz_acct_block'), ready: fc.constantFrom(0, 2) }), { maxLength: 3 }), { nil: undefined })
})

describe('CA4', () => {
  it('CA4 standing, first match wins', () => {
    fc.assert(fc.property(made, m => {
      const expected = m.accounts?.map((a, i) => ({ account: `a${i}`, platform: 'youtube', campaigns: [{ campaign: 'id1', title: 'A', expected_usd: 1, ...a }] }))
      const posts = m.postedDays === null ? [] : [{ id: 1, account: 'a0', campaign: 'A', campaign_key: 'k', posted_at: ago(m.postedDays * DAY), submission: 'submitted', status: m.failedTry ? 'failed' : 'posted' }]
      const [r] = rows({ campaigns: [{ id: 'id1', key: 'k', title: 'A', source: 'vyro', status: m.status, closed: m.closed, paused: m.paused, blocked: m.blocked, footage: m.footage, ready: m.ready }], expected, posts })
      const list = m.accounts ?? []
      const free = list.filter(a => !a.blocked)
      const blocked = list.length ? free.length === 0 : m.blocked !== ''
      const may = expected ? free.length > 0 : m.paused === false && m.closed === false
      const hasReady = list.length ? free.some(a => a.ready > 0) : m.ready > 0
      const recent = !m.failedTry && m.postedDays !== null && m.postedDays <= 3 && !m.footage
      const want = ['closed', 'ended', 'expired', 'full', 'done'].includes(m.status ?? '') || (m.closed === true && m.status !== 'gated') ? 'closed'
        : blocked || m.paused === true || m.status === 'gated' || m.status === 'paused' ? 'skipped'
        : m.status !== 'joined' ? 'open'
        : may && (hasReady || recent) ? 'works' : 'joined'
      expect(r.standing).toBe(want)
    }), { numRuns: 4000 })
  })
})

describe('CA12', () => {
  it('CA12 a skipped campaign that names no reason gets one', () => {
    const money = fc.constantFrom<number | undefined>(undefined, 0, 50, 100, 140)
    fc.assert(fc.property(money, money, fc.boolean(), (total, spent, gated) => {
      const [r] = rows({ campaigns: [{ title: 'A', source: 'vyro', status: gated ? 'gated' : 'joined', paused: gated ? false : true, budget_total: total, budget_spent: spent }] })
      const left = total === undefined || spent === undefined ? null : Math.max(0, total - spent)
      expect(r.standing).toBe('skipped')
      expect(r.why).toEqual([gated ? 'Does not pass the checks of the bot' : left === 0 ? 'Its budget is used up' : 'Paused or out of budget'])
    }))
  })
})

describe('CA9', () => {
  const exp = (c: object, more = 0) => [{ account: 'a1', platform: 'youtube', more, campaigns: [c] }]
  it('CA9 a row of expected joins by id, else by a title only one campaign has', () => {
    fc.assert(fc.property(fc.constantFrom('id1', 'other', undefined), fc.boolean(), (ref, twin) => {
      const campaigns = [{ id: 'id1', title: 'A', source: 'vyro' }, ...(twin ? [{ id: 'id2', title: 'A', source: 'vyro' }] : [])]
      const got = rows({ campaigns, expected: exp({ campaign: ref, title: 'A', expected_usd: 3 }) })
      const first = got.find(r => r.id === 'id1')!
      expect(first.accounts.length).toBe(ref === 'id1' || (ref === undefined && !twin) ? 1 : 0)
      if (twin) expect(got.find(r => r.id === 'id2')!.accounts).toHaveLength(0)
    }))
  })
  it('CA9 joined, expected complete and names no account: it fits none of them; a cut list says nothing', () => {
    const c = { id: 'id1', title: 'A', source: 'vyro', status: 'joined' }
    expect(rows({ campaigns: [c], expected: [] })[0].why).toContain('Fits none of our accounts')
    expect(rows({ campaigns: [c], expected: exp({ campaign: 'zz', title: 'Z' }, 4) })[0].why).not.toContain('Fits none of our accounts')
    expect(rows({ campaigns: [c] })[0].why).not.toContain('Fits none of our accounts')
  })
})

describe('CA10', () => {
  const two = (v: number) => Number(v.toPrecision(2))
  const comma = (v: number) => v.toLocaleString('en-US')
  it('CA10 "No pay expected" exactly when there are rows and every one expects 0', () => {
    fc.assert(fc.property(fc.array(fc.constantFrom<number | null>(0, 0, 0.5, 12, null), { maxLength: 4 }), list => {
      const expected = list.map((v, i) => ({ account: `a${i}`, campaigns: [{ campaign: 'id1', expected_usd: v, reason: 'Made-up why.' }] }))
      const [r] = rows({ campaigns: [{ id: 'id1', title: 'A', source: 'vyro' }], expected })
      expect(r.noPay !== null).toBe(list.length > 0 && list.every(v => v === 0))
    }), { numRuns: 500 })
  })
  it('CA10 the reason speaks for the closest free account, rounded, "Probably" when assumed', () => {
    const views = fc.option(fc.integer({ min: 100, max: 2_000_000 }), { nil: null })
    fc.assert(fc.property(fc.integer({ min: 3_000_000, max: 9_000_000 }), fc.uniqueArray(views, { minLength: 1, maxLength: 3 }), fc.boolean(), (need, usual, assumed) => {
      const expected = usual.map((u, i) => ({ account: `a${i}`, median_views: u, campaigns: [{ campaign: 'id1', need, need_assumed: assumed, expected_usd: 0 }] }))
      const text = rows({ campaigns: [{ id: 'id1', title: 'A', source: 'vyro' }], expected })[0].noPay!
      const best = usual.reduce<number | null>((a, b) => (b !== null && (a === null || b > a) ? b : a), null)
      expect(text).toContain(assumed ? 'Probably needs' : 'Needs')
      if (!assumed) expect(text).not.toContain('Probably')
      expect(text).toContain(comma(two(need)))
      if (best === null) expect(text).not.toMatch(/\b0\b|almost none/)
      else expect(text).toContain(comma(two(best)))
    }), { numRuns: 500 })
  })
  it('CA10 numbers that would round alike are exact', () => {
    const expected = [{ account: 'a', median_views: 24_600, campaigns: [{ campaign: 'id1', need: 25_400, expected_usd: 0 }] }]
    const text = rows({ campaigns: [{ id: 'id1', title: 'A', source: 'vyro' }], expected })[0].noPay!
    expect(text).toContain('25,400')
    expect(text).toContain('24,600')
  })
})

describe('CA11', () => {
  it('CA11 expected is the largest of the accounts, unknown if none says, and never money on Home', () => {
    fc.assert(fc.property(fc.array(fc.option(usd, { nil: null }), { maxLength: 4 }), list => {
      const s = { campaigns: [{ id: 'id1', title: 'A', source: 'vyro' }], expected: list.map((v, i) => ({ account: `a${i}`, campaigns: [{ campaign: 'id1', expected_usd: v }] })) }
      const known = list.filter((v): v is number => v !== null)
      expect(rows(s)[0].expected).toBe(known.length ? Math.max(...known) : null)
      const m = desk(s).money
      expect([m.paid, m.approved, m.pending, m.estimate]).toEqual([null, null, null, null])
    }))
  })
})

describe('RE1', () => {
  it('RE1 the number of a group is num(views_mean); the estimate in dollars and the share never stand in', () => {
    const v = fc.oneof(junk, fc.integer({ min: -50, max: 50 }))
    fc.assert(fc.property(fc.array(v, { minLength: 1, maxLength: 6 }), list => {
      const learned = list.map((x, i) => ({ dimension: 'caption_preset', arm: `arm${i}x`, n: 9, views_mean: x, value_mean_usd: 4, share: 0.5 }))
      const arms = lessons(status({ research: { learned } }))![0].arms
      for (const [i, x] of list.entries()) expect(arms.find(a => a.name.toLowerCase() === `arm${i}x`)!.value).toBe(wantNum(x))
    }), { numRuns: 800 })
  })
})
