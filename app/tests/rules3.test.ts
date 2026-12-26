// The rule text of the last builder commit: CA1 (marketplace id), CA4, CA12, OP3, OP10, OP11, OP15, OP18, OP19,
// CL5, CA2, CA5, AC1, RE1. Made-up data only; every expected value is worked out from the rule.
import * as fc from 'fast-check'
import { describe, expect, it } from 'vitest'
import { accountName } from '../src/desk/accounts'
import { campaignRows, whyBlocked } from '../src/desk/campaigns'
import { clipRows } from '../src/desk/clips'
import { lessons } from '../src/desk/learn'
import { toDesk, toPost } from '../src/desk/model'
import type { RawStatus } from '../src/desk/types'
import { NOW, ago, campaign, fileUrl, junk, sub, usd, wantNum } from './make'

const desk = (o: object) => toDesk({ time: ago(2), loop: { alive: true }, paused: false, blocks: [], muted: [], ...o } as RawStatus, NOW)
const rows = (campaigns: unknown[], app = [] as ReturnType<typeof campaign>[]) => campaignRows({ campaigns } as RawStatus, app, NOW)
const lower = (list: string[]) => list.map(x => x.toLowerCase())
const uniq = <T>(list: T[]) => [...new Set(list)]

describe('CA1 market id', () => {
  const source = fc.constantFrom('vyro', 'clipster', 'contentrewards')
  const id = fc.constantFrom('m1', 'm2', 'm3')
  it('CA1 joined by the marketplace\'s own id, within one marketplace and only once on each side', () => {
    const bot = fc.record({ source, market: fc.option(id, { nil: null }) })
    const app = fc.record({ source, id, prefix: fc.constantFrom('', 'vyro-', 'clipster-') })
    fc.assert(fc.property(fc.array(bot, { maxLength: 5 }), fc.array(app, { maxLength: 5 }), (b, a) => {
      const theirs = a.map(c => {
        const sent = c.prefix + c.id
        // the prefix comes off only when it is the prefix of the campaign's own marketplace
        const own = (c.source === 'vyro' || c.source === 'clipster') && c.prefix === `${c.source}-` ? c.id : sent
        return { source: c.source, sent, own }
      })
      const pairs = b.filter(c => c.market !== null
        && b.filter(x => x.source === c.source && x.market === c.market).length === 1
        && theirs.filter(x => x.source === c.source && x.own === c.market).length === 1).length
      const out = rows(
        b.map((c, i) => ({ title: `Bot ${i}`, source: c.source, market_id: c.market })),
        theirs.map((c, i) => campaign({ id: c.sent, source: c.source as 'vyro', title: `App ${i}`, url: `https://example.com/app${i}` }))
      )
      expect(out).toHaveLength(b.length + a.length - pairs)
    }), { numRuns: 1000 })
  })
  it('CA1 an app campaign joins its bot row by market id, and the bot title stays', () => {
    const out = rows(
      [{ title: 'Bot title', source: 'clipster', market_id: 'abc' }],
      [campaign({ id: 'clipster-abc', source: 'clipster', title: 'Other words', url: 'https://example.com/o', max_payout_per_clip: 7 })]
    )
    expect(out.map(r => [r.title, r.maxPayout])).toEqual([['Bot title', 7]])
  })
})

describe('CA2 app value', () => {
  it('CA2 the app\'s own remaining value first, else total minus spent, only where the bot says nothing', () => {
    const n = fc.option(usd, { nil: null })
    fc.assert(fc.property(n, n, n, n, n, (bt, bs, rem, t, s) => {
      const [r] = rows(
        [{ title: 'A', source: 'vyro', budget_total: bt, budget_spent: bs }],
        [campaign({ title: 'A', budget_remaining: rem, budget_total: t, budget_spent: s })]
      )
      const bot = bt === null || bs === null ? null : Math.max(0, bt - bs)
      const app = rem ?? (t === null || s === null ? null : Math.max(0, t - s))
      expect(r.budgetLeft).toBe(bot ?? app)
    }))
  })
})

describe('CA4 new fields', () => {
  it('CA4 standing without expected, with paused and closed possibly not known', () => {
    const flag = fc.constantFrom(true, false, null)
    fc.assert(fc.property(
      fc.constantFrom('joined', 'open', 'closed', 'ended', 'expired', 'full', 'done', 'paused', 'gated'), flag, flag,
      fc.constantFrom(undefined, 'zz_stop_code'), fc.constantFrom(0, 3),
      (status, closed, paused, blocked, ready) => {
        const [r] = rows([{ title: 'A', source: 'vyro', status, closed, paused, blocked, ready }])
        const want = ['closed', 'ended', 'expired', 'full', 'done'].includes(status) || (closed === true && status !== 'gated') ? 'closed'
          : blocked || paused === true || status === 'gated' || status === 'paused' ? 'skipped'
          : status !== 'joined' ? 'open'
          : paused === false && closed === false && ready > 0 ? 'works' : 'joined'
        expect(r.standing).toBe(want)
      }), { numRuns: 1000 })
  })
})

describe('CA12 reasons', () => {
  const codes = fc.uniqueArray(fc.constantFrom('zz_red_one', 'zz_blue_two', 'zz_green_three', 'zz_grey_four'), { maxLength: 3 })
  it('CA12 CA13 codes of pause, gate and block: all kept for the dialog, none twice, "Reason unknown" in the row', () => {
    fc.assert(fc.property(fc.boolean(), fc.boolean(), codes, codes, codes, (paused, gated, pw, gw, bl) => {
      const [r] = rows([{ title: 'A', source: 'vyro', status: gated ? 'gated' : 'joined', paused, paused_why: pw.join(', ') || null, gated_why: gw.join(', ') || null, blocked: bl.join(', ') || undefined }])
      const want = uniq([...(paused ? pw : []), ...(gated ? gw : []), ...bl])
      expect([...r.codes].sort()).toEqual([...want].sort())
      if (want.length) expect(r.why).toEqual(['Reason unknown'])
      else if (paused && !gated) expect(r.why).toEqual(['Paused or out of budget'])
      else if (gated && !paused) expect(r.why).toEqual(['Does not pass the checks of the bot'])
      else if (!paused && !gated) expect(r.why).toEqual([])
    }), { numRuns: 1000 })
  })
  it('CA13 with a reason in words beside it, "Reason unknown" is not drawn', () => {
    const [r] = rows([{ title: 'A', source: 'vyro', status: 'gated', gated_why: 'zz_red_one, campaign_ended' }])
    expect(r.why).toHaveLength(1)
    expect(r.why[0]).not.toBe('Reason unknown')
    expect(r.why[0]).not.toContain('_')
    expect(r.codes).toEqual(['zz_red_one'])
  })
  it('CA13 an account with only unknown codes adds no "Reason unknown" beside the campaign\'s reason in words', () => {
    const both = (blocked: string | undefined) => campaignRows({
      campaigns: [{ title: 'A', source: 'vyro', status: 'joined', blocked }],
      expected: [{ account: 'a', platform: 'youtube', campaigns: [{ title: 'A', blocked: 'zz_acct_code' }] }]
    } as RawStatus, [], NOW)[0]
    const known = both('campaign_ended')
    expect(known.why).toHaveLength(1)
    expect(known.why).not.toContain('Reason unknown')
    expect(known.codes).toEqual(['zz_acct_code'])
    expect(both(undefined).why).toEqual(['Reason unknown'])
  })
  it('CA13 unknown codes among warnings and failed checks are only kept for the dialog', () => {
    const [r] = rows([{ title: 'A', source: 'vyro', status: 'joined', warnings: 'zz_warn_code', rejects: 'zz_check_code 3' }])
    expect(JSON.stringify([r.why, r.warn, r.failed])).not.toMatch(/zz/i)
    expect(r.codes.join('\n')).toContain('zz_warn_code')
    expect(r.codes.join('\n')).toContain('zz_check_code')
  })
  it('CA12 a paused campaign with a spent budget and no named reason', () => {
    for (const paused_why of [null, undefined, 'paused']) {
      const [r] = rows([{ title: 'A', source: 'vyro', status: 'joined', paused: true, paused_why, budget_total: 10, budget_spent: 10 }])
      expect(r.why).toEqual(['Its budget is used up'])
    }
  })
  it('CA12 pause and gate reasons are not read from a campaign that is neither', () => {
    const [r] = rows([{ title: 'A', source: 'vyro', status: 'joined', paused: false, paused_why: 'zz_red_one', gated_why: 'zz_blue_two' }])
    expect([r.why, r.standing]).toEqual([[], 'joined'])
  })
  it('CA12 paused not known is neither paused nor free to work on', () => {
    const [r] = rows([{ title: 'A', source: 'vyro', status: 'joined', paused: null, closed: false, paused_why: 'zz_red_one', ready: 3 }])
    expect([r.standing, r.why]).toEqual(['joined', []])
  })
})

describe('CA5 underscores', () => {
  const piece = fc.constantFrom('a_b', 'zz_new', 'requirements: ', 'not allowed: ', 'site demands ', 'page status: ', 'paused', ' ', ', ', '; ', ':', '_', 'word', '(', ')')
  const outside = (s: string) => s.replace(/https?:\/\/\S+/g, '')
  it('CA5 no reason shows an underscore, except inside a web address, from the bot or the app', () => {
    const textOf = fc.array(piece, { minLength: 1, maxLength: 8 }).map(p => p.join(''))
    fc.assert(fc.property(textOf, t => {
      for (const why of whyBlocked(t)) expect(outside(why)).not.toContain('_')
      for (const r of rows([], [campaign({ gated: true, gate_reasons: [t] })])) for (const why of r.why) expect(outside(why)).not.toContain('_')
    }), { numRuns: 1000 })
  })
  it('CA5 one dialog entry per code, with or without "requirements: "', () => {
    for (const front of ['', 'requirements: ']) {
      const [r] = rows([{ title: 'A', source: 'vyro', status: 'joined', blocked: `${front}zz_red_one; zz_blue_two` }])
      expect(r.codes).toEqual(['zz_red_one', 'zz_blue_two'])
    }
  })
})

describe('OP3 new text', () => {
  const post = fc.record({
    kind: fc.constantFrom('pending', 'approved', 'rejected', 'warm'),
    payable: fc.option(usd, { nil: null }), need: fc.constantFrom<number | null>(500, null), views: fc.constantFrom<number | null>(1000, null)
  })
  it('OP3 the sum is over waiting posts that are no warm-up, with what is left out and what has no minimum counted', () => {
    fc.assert(fc.property(fc.array(post, { maxLength: 6 }), fc.constantFrom(0, 2), (list, omitted) => {
      const m = desk({
        posts_omitted: omitted,
        posts: list.map((p, i) => ({
          id: i, account: 'a', submission: p.kind === 'approved' ? 'approved' : p.kind === 'rejected' ? 'rejected' : 'submitted',
          warmup: p.kind === 'warm', views: p.views, need: p.need, est_payable_usd: p.payable
        }))
      }).money
      const w = list.filter(p => p.kind === 'pending')
      const known = w.filter(p => p.views !== null && p.payable !== null)
      expect(m.estimateWaiting).toBe(w.length + omitted)
      expect(m.estimateLeftOut).toBe(w.length - known.length + omitted)
      if (w.length + omitted === 0) expect(m.estimate).toBe(0)
      else if (known.length === 0) expect(m.estimate).toBeNull()
      else {
        expect(m.estimate).toBeCloseTo(known.reduce((n, p) => n + p.payable!, 0), 6)
        expect(m.estimatePosts).toBe(known.filter(p => p.payable! > 0).length)
        expect(m.estimateNoMin).toBe(known.filter(p => p.need === null).length)
      }
    }), { numRuns: 1000 })
  })
  it('OP3 no list of posts is unknown, not 0', () => {
    expect([desk({}).money.estimate, desk({}).money.estimateWaiting]).toEqual([null, null])
  })
})

describe('OP10 new text', () => {
  const plan = fc.record({
    slot: fc.constantFrom('absent', 'null', 'time'),
    reason: fc.constantFrom(undefined, 'no pacing slot: x', 'machine-wide post gap', 'outside active hours', 'zq other reason'),
    action: fc.constantFrom(undefined, 'would_post'), active: fc.constantFrom(undefined, false), clip: fc.constantFrom(undefined, 'A clip')
  })
  const raw = (p: { slot: string; reason?: string; action?: string; active?: boolean; clip?: string }) => ({
    account: 'a', reason: p.reason, action: p.action, active: p.active, clip_title: p.clip,
    ...(p.slot === 'absent' ? {} : { next_slot_at: p.slot === 'null' ? null : ago(-60) })
  })
  const waiting = (r?: string) => !r || r !== 'zq other reason'
  it('OP10 "Not set yet" for a null time with a waiting or no reason; another reason is shown alone', () => {
    fc.assert(fc.property(plan, p => {
      const { next } = desk({ post_plan: [raw(p)] }).lanes[0]
      if (p.action === 'would_post') expect(next.posting).toBe(true)
      else if (p.active === false) expect(next.why).toBe('Account is switched off')
      else if (!waiting(p.reason)) expect(next.why).toBe('zq other reason')
      else if (p.slot === 'null') expect(next.why).toBe('Not set yet')
      else expect(next.why).not.toBe('Not set yet')
      if (p.slot === 'time' && p.reason && waiting(p.reason) && p.active !== false && p.action !== 'would_post') expect(next.why).toBeNull()
    }), { numRuns: 1000 })
  })
  it('OP10 the column is drawn only when some row says something about the next post', () => {
    fc.assert(fc.property(fc.array(plan, { minLength: 1, maxLength: 3 }), list => {
      const says = list.some(p => p.action === 'would_post' || p.slot === 'time' || !!p.clip || p.active === false || !waiting(p.reason) || p.slot === 'null')
      expect(desk({ post_plan: list.map((p, i) => ({ ...raw(p), account: `a${i}` })) }).planned).toBe(says)
    }), { numRuns: 1000 })
  })
})

describe('OP11 new text', () => {
  const stop = (o: object) => desk({ muted: [{ lane: 'post', status: 'needs_owner', on_purpose: false, ...o }] }).needs[0].next
  const END = '2027-03-15T12:00:00Z'
  const day = /15 Mar|Mar 15/
  it('OP11 words and end time: both, only one, or neither', () => {
    const until = 'zz the moon turns'
    for (const u of [until, undefined]) for (const e of [END, undefined, 'not a time']) {
      const next = stop({ until: u, until_at: e })
      const end = e === END
      expect(next.includes('Starts again')).toBe(u !== undefined || end)
      expect(next.includes(`when ${until}`)).toBe(u === until)
      expect(next.includes('at the latest')).toBe(end)
      if (end) expect(next).toMatch(day)
      if (u && end) expect(next).toMatch(/when zz the moon turns, or .+ at the latest/)
      if (!u && end) expect(next).toMatch(/Starts again [^,]*(15 Mar|Mar 15).* at the latest/)
    }
  })
  it('OP11 an end that is over is named as overdue, not as still to come', () => {
    for (const until of ['zz the moon turns', undefined]) {
      const next = stop({ until, until_at: '2026-03-15T12:00:00Z' })
      expect(next).toContain('Should have started again')
      expect(next).toMatch(day)
      expect(next).not.toContain('at the latest')
      expect(next).not.toContain('Starts again')
    }
  })
  it('OP11 "new bot code is installed" is "after the next update"', () => {
    expect(stop({ until: 'new bot code is installed' })).toContain('Starts again after the next update')
  })
  it('OP11 the longer stop texts of the bot speak of the next update too', () => {
    for (const tail of ['or at the latest at its end time', 'or a few hours have passed']) {
      const next = stop({ until: `new bot code is installed, ${tail}` })
      expect(next).toContain('after the next update')
      expect(next).not.toContain('new bot code')
    }
  })
  it('OP11 "nothing to do" is known only when both lists are lists of objects', () => {
    const list = fc.constantFrom<unknown>([], [{}], [null], [1], ['x'], [[]], 'x', {}, null, undefined)
    const good = (v: unknown) => Array.isArray(v) && v.every(x => typeof x === 'object' && x !== null && !Array.isArray(x))
    fc.assert(fc.property(list, list, (blocks, muted) => {
      expect(desk({ blocks, muted }).needsKnown).toBe(good(blocks) && good(muted))
    }), { numRuns: 500 })
  })
})

describe('OP15 new text', () => {
  const state = fc.constantFrom(undefined, 'submitted', 'approved', 'paid', 'rejected', 'none')
  it('OP15 a warm-up has no campaign and no estimate, whatever submission or marketplace says', () => {
    fc.assert(fc.property(state, state, fc.boolean(), (submission, market_status, flag) => {
      const p = toPost({ submission, market_status, warmup: flag || undefined, campaign: flag ? 'Made Up Show' : 'warm-up: Some Person', campaign_key: 'k', views: 1000, need: 500, est_usd: 4, est_payable_usd: 4 }, {}, 0)
      expect([p.warmup, p.campaign, p.campaignKey, p.estimate]).toEqual([true, null, null, null])
    }))
  })
  it('OP15 a stored clip flagged as a warm-up has no campaign, and nothing handed in gives it one', () => {
    const [r] = clipRows({ stored_clips: [{ clip_id: 'w', warmup: true, campaign: 'Made Up Show', state: 'ready' }] }, null, [], fileUrl)
    expect([r.warmup, r.campaign]).toEqual([true, null])
    const url = 'https://www.youtube.com/shorts/AAAAAAAAAA1'
    const [p] = clipRows({ posts: [{ id: 1, warmup: true, url }] }, null, [sub({ post_url: url })], fileUrl)
    expect([p.warmup, p.campaign]).toEqual([true, null])
  })
})

describe('OP18 new text', () => {
  it('OP18 the list when it is complete, else the bot\'s count', () => {
    const list = fc.option(fc.array(fc.constantFrom('ready', 'held', 'blocked'), { maxLength: 6 }), { nil: undefined })
    fc.assert(fc.property(list, fc.constantFrom(undefined, 0, 4), junk, (states, omitted, count) => {
      const d = desk({ stored_clips: states?.map((state, i) => ({ clip_id: `${i}`, state })), stored_clips_omitted: omitted, clips: { ready: count } })
      expect(d.clips.ready).toBe(states && !omitted ? states.filter(s => s === 'ready').length : wantNum(count))
    }), { numRuns: 1000 })
  })
})

describe('OP19', () => {
  const url = 'https://www.youtube.com/shorts/AAAAAAAAAA1'
  it('OP19 the approved amount of a post is net_usd, else unknown', () => {
    fc.assert(fc.property(fc.oneof(junk, usd), net_usd => {
      expect(toPost({ net_usd: net_usd as number }, {}, 0).net).toBe(wantNum(net_usd))
    }), { numRuns: 1000 })
  })
  it('OP19 while the bot does not know it, the app\'s own submission of the same post fills it', () => {
    fc.assert(fc.property(fc.option(usd, { nil: null }), usd.filter(v => v > 0), (net, mine) => {
      const [r] = clipRows({ posts: [{ id: 1, url, submission: 'approved', net_usd: net }] }, null,
        [sub({ post_url: url, cr_status: 'approved', accrued_net_usd: mine, last_synced_at: ago(5) })], fileUrl)
      expect(r.net).toBe(net ?? mine)
    }))
  })
  it('OP19 amounts of posts are never added to the total', () => {
    fc.assert(fc.property(fc.array(usd, { maxLength: 4 }), nets => {
      const m = desk({ money: { approved_net_usd: 3 }, posts: nets.map((net_usd, i) => ({ id: i, submission: 'approved', net_usd })) }).money
      expect(m.approved).toBe(3)
    }))
  })
})

describe('CL5 new text', () => {
  it('CL5 views with warm-ups are the bot\'s own sum, never added up here', () => {
    fc.assert(fc.property(fc.oneof(junk, usd), v => {
      const d = desk({ earnings: { views: 10, tracked: 1, views_with_warmups: v }, accounts: [{ account: 'a', views: 111 }] })
      expect(d.views.withWarmups).toBe(wantNum(v))
    }), { numRuns: 1000 })
  })
})

describe('AC1 handle', () => {
  it('AC1 an Instagram handle carries exactly one "@", others none, however many are sent', () => {
    fc.assert(fc.property(fc.integer({ min: 0, max: 4 }), fc.constantFrom('instagram', 'youtube', 'tiktok'), (n, platform) => {
      const name = accountName('zz_id', { accounts: [{ account: 'zz_id', platform, handle: '@'.repeat(n) + 'madeup' }] })
      expect(name).toBe(platform === 'instagram' ? '@madeup' : 'madeup')
    }))
  })
})

describe('RE1 order', () => {
  const known = [['hook_archetype', 'Opening'], ['length_bucket', 'Length'], ['caption_preset', 'Caption style'], ['hour_block', 'Time of day'], ['campaign_group', 'Campaign']] as const
  it('RE1 known dimensions first in their order, others in the order sent, none dropped', () => {
    const dims = fc.shuffledSubarray([...known.map(k => k[0]), 'zz_new_thing', 'zz_other'], { minLength: 1 })
    fc.assert(fc.property(dims, list => {
      const out = lessons({ research: { learned: list.map(dimension => ({ dimension, arm: 'x', n: 5, views_mean: 1 })) } })!
      const want = [...known.filter(k => list.includes(k[0])).map(k => k[1].toLowerCase()), ...list.filter(d => d.startsWith('zz_')).map(d => d.replace(/_/g, ' '))]
      expect(lower(out.map(l => l.title))).toEqual(want)
    }))
  })
})

describe('OP2 status files', () => {
  const fields = fc.oneof(junk, fc.constantFrom<unknown>([null], [1, 'x'], { a: 1 }))
  it('OP2 nothing in the new fields, or a list of the wrong kind, stops the reading', () => {
    fc.assert(fc.property(fields, fields, fields, fields, (a, b, c, d) => {
      const s = {
        time: ago(1), posts: [{ id: 1, net_usd: a, warmup: b, history: c }], stored_clips: c, muted: d, blocks: a,
        earnings: { views_with_warmups: b },
        campaigns: [{ title: 'A', paused: a, paused_why: b, gated_why: c, market_id: d, closed: a, status: 'gated' }]
      } as unknown as RawStatus
      expect(() => { toDesk(s, NOW); campaignRows(s, [], NOW); clipRows(s, null, [], fileUrl) }).not.toThrow()
    }), { numRuns: 1000 })
  })
})
