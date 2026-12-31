// The rules as worded with 6a324ad: OP3, OP11, OP16, OP20, OP22, CA2, CA3, CA14, CL6, CL7, CL8, CL12, RE2, RE6.
// Expected values are worked out from the rule texts.
import * as fc from 'fast-check'
import { describe, expect, it } from 'vitest'
import { byFigure, campaignRows, cutOff } from '../src/desk/campaigns'
import { clipRows, sortRows } from '../src/desk/clips'
import { changeWords, lessons } from '../src/desk/learn'
import { clipName, isShort, toDesk, toPost } from '../src/desk/model'
import type { RawPost, RawStatus } from '../src/desk/types'
import { NOW, ago, campaign, count, fileUrl, junk, row } from './make'

const post = (o: Record<string, unknown>, status: object = {}) => toPost(o as RawPost, status as RawStatus, 0)
const rows = (status: object) => clipRows(status as RawStatus, null, [], fileUrl)
const low = (s: string | null | undefined) => s?.toLowerCase()

describe('OP22', () => {
  const unpaid = fc.constantFrom<unknown>(true, true, false, null, undefined, 'true', 1)
  const own = fc.constantFrom('paid', 'rejected', 'approved', 'submitted', 'not needed', 'none', 'queued', null)
  const status = fc.constantFrom('posted', 'pending', 'unknown', 'lost', 'failed', 'failed_safe', undefined)
  it('OP22 unpaid stands after the states of the submission and of the delivery, before "no campaign" and "not submitted"', () => {
    fc.assert(fc.property(unpaid, own, status, fc.boolean(), (u, o, s, warmup) => {
      const delivery = ({ pending: 'posting', unknown: 'unconfirmed', lost: 'lost' } as Record<string, string>)[s ?? '']
      const want = s === 'failed' || s === 'failed_safe' ? 'failed'
        : o === 'paid' ? 'paid' : o === 'rejected' ? 'rejected' : o === 'approved' ? 'approved' : o === 'submitted' ? 'pending'
        : delivery ? delivery
        : warmup ? 'warmup'
        : u === true ? 'unpaid'
        : o === 'not needed' ? 'no_campaign' : o === 'none' ? 'not_submitted' : 'unknown'
      expect(post({ unpaid: u, submission: o, status: s, warmup, campaign: 'Made Up Show' }).state).toBe(want)
    }), { numRuns: 2000 })
  })
  it('OP22 an unpaid post has no campaign and no estimate, whatever other fields say', () => {
    fc.assert(fc.property(own, status, (o, s) => {
      const p = post({ unpaid: true, submission: o, status: s, campaign: 'Made Up Show', campaign_key: 'k1', views: 9000, need: 10, est_usd: 5 }, { campaigns: [{ key: 'k1', title: 'Made Up Show', cpm: { youtube: 2 } }] })
      expect([p.unpaid, p.campaign, p.campaignKey, p.estimate]).toEqual([true, null, null, null])
    }))
  })
  it('OP22 a warm-up is a warm-up, not unpaid; anything but true says nothing', () => {
    expect(post({ unpaid: true, warmup: true }).unpaid).toBe(false)
    for (const u of [false, null, undefined, 'true', 1, {}]) expect(post({ unpaid: u, campaign: 'A', submission: 'none' })).toMatchObject({ unpaid: false, campaign: 'A', state: 'not_submitted' })
  })
  it('OP3 OP22 the estimate is over waiting posts that are not unpaid', () => {
    const p = fc.record({ unpaid: fc.boolean(), submission: fc.constantFrom('submitted', 'approved'), est: fc.integer({ min: 1, max: 100 }) })
    fc.assert(fc.property(fc.array(p, { minLength: 1, maxLength: 8 }), list => {
      const posts = list.map((x, i) => ({ id: i, submission: x.submission, unpaid: x.unpaid, views: 100, need: 10, est_usd: x.est }))
      const paying = list.filter(x => !x.unpaid && x.submission === 'submitted')
      const m = toDesk({ time: ago(1), posts } as RawStatus, NOW).money
      expect(m.estimate).toBe(paying.reduce((n, x) => n + x.est, 0))
      expect(m.estimateWaiting).toBe(paying.length)
    }))
  })
})

describe('OP20', () => {
  const state = fc.constantFrom('pending', 'approved', 'paid', 'rejected', 'posting', 'failed', 'unpaid', 'waiting', 'held')
  const n = fc.option(fc.integer({ min: 0, max: 20 }), { nil: null })
  it('OP20 short if and only if no warm-up and not unpaid, pending or approved, both known and views below need', () => {
    fc.assert(fc.property(state, fc.boolean(), fc.boolean(), n, n, (s, warmup, unpaid, views, need) => {
      const want = !warmup && !unpaid && (s === 'pending' || s === 'approved') && views !== null && need !== null && views < need
      expect(isShort(row({ state: s as never, warmup, unpaid, views, need }))).toBe(want)
    }), { numRuns: 2000 })
  })
})

const CODES: Record<string, string> = {
  security_check: 'The platform asked for a security check',
  login_required: 'The account was signed out',
  action_blocked: 'The platform limited this account',
  copyright: 'Stopped because of a copyright notice',
  interrupted: 'The upload was interrupted',
  bot_fault: 'A fault in the bot stopped it',
  page_step_failed: 'The upload page did not work as expected'
}
describe('OP16 failure_code', () => {
  const code = fc.constantFrom(...Object.keys(CODES))
  const other = fc.constantFrom<unknown>('other', 'zq_new', 'toString', '__proto__', 'constructor', null, undefined, '', 5, {})
  const text = fc.constantFrom(['zq the box is gone', 'zq the box is gone'], ['blocked: login_required', 'The account was signed out'], ['step failed: zq', 'The upload page did not work as expected'], ['blocked: challenge', 'The platform asked for a security check'])
  const broken = fc.constantFrom('failed', 'failed_safe', 'lost', 'unknown')
  it('OP16 a known code decides first, with or without an error', () => {
    fc.assert(fc.property(broken, code, fc.option(text, { nil: undefined }), (status, failure_code, t) => {
      const p = post({ status, failure_code, error: t?.[0] })
      expect(p.reason).toBe(CODES[failure_code])
      if (status.startsWith('failed') && t) expect(p.raw ?? p.reason).toBe(t[0])
    }), { numRuns: 1000 })
  })
  it('OP16 "other", an unknown code or none: the text decides', () => {
    fc.assert(fc.property(fc.constantFrom('failed', 'failed_safe'), other, text, (status, failure_code, [sent, drawn]) => {
      expect(post({ status, failure_code, error: sent }).reason).toBe(drawn)
    }), { numRuns: 600 })
  })
  it('OP16 a rejection note stands before the code', () => {
    fc.assert(fc.property(broken, code, (status, failure_code) => {
      expect(post({ status, failure_code, rejection_note: 'zq note' }).reason).toBe('zq note')
    }))
  })
  it('OP16 a code says nothing about a post that did not fail or get lost', () => {
    fc.assert(fc.property(fc.constantFrom('posted', undefined), code, (status, failure_code) => {
      expect(post({ status, submission: 'submitted', failure_code }).reason).toBeNull()
    }))
  })
  it('OP16 a post without posted_at is dated by tried_at: its place by time and its name', () => {
    const mins = fc.uniqueArray(fc.integer({ min: 1, max: 9000 }), { minLength: 2, maxLength: 6 })
    fc.assert(fc.property(mins, fc.array(fc.boolean(), { minLength: 6, maxLength: 6 }), (list, tried) => {
      const posts = list.map((m, i) => ({ id: m, account: 'a', platform: 'youtube', ...(tried[i] ? { status: 'failed', tried_at: ago(m) } : { posted_at: ago(m), submission: 'submitted' }) }))
      const got = sortRows(rows({ posts }), 'new')
      expect(got.map(r => Number(r.id))).toEqual([...list].sort((a, b) => a - b))
      for (const r of got) expect(clipName(r, 'Acct', NOW)).toBe(clipName(row({ platform: 'youtube', postedAt: ago(Number(r.id)) }), 'Acct', NOW))
    }))
  })
})

describe('CL8 post_failed', () => {
  const tries = fc.uniqueArray(fc.integer({ min: 1, max: 5000 }), { maxLength: 4 })
  it('CL8 a stored "posting failed" gives way to the newest failed try, else it stays a row', () => {
    fc.assert(fc.property(tries, fc.constantFrom('blocked', 'held'), (list, state) => {
      // catalogue ruling: the bot sends the newest try first (its rule AD7), so an oldest-first input is outside the contract
      const posts = [...list].sort((x, y) => x - y).map(m => ({ id: 10_000 - m, account: 'a', clip_id: 'k', status: 'failed', tried_at: ago(m), error: `zq try ${m}` }))
      const got = rows({ posts, stored_clips: [{ clip_id: 'k', title: 'T', state, why_code: 'post_failed', why: 'posting failed' }] })
      expect(got).toHaveLength(1)
      if (list.length) expect([got[0].state, got[0].reason]).toEqual(['failed', `zq try ${Math.min(...list)}`])
      else expect(got[0].state).toBe(state)
    }))
  })
  it('CL8 tries sent newest first: the newest one stands for the clip, without any it stays a row', () => {
    const posts = [1, 2].map(m => ({ id: 9 - m, clip_id: 'k', status: 'failed', tried_at: ago(m), error: `zq try ${m}` }))
    const stored_clips = [{ clip_id: 'k', title: 'T', state: 'blocked', why_code: 'post_failed', why: 'posting failed' }]
    expect(rows({ posts, stored_clips }).map(r => [r.state, r.reason])).toEqual([['failed', 'zq try 1']])
    expect(rows({ posts: [], stored_clips }).map(r => r.state)).toEqual(['blocked'])
  })
  it('CL8 any other stored clip still stands for its clip', () => {
    const got = rows({ posts: [{ id: 1, clip_id: 'k', status: 'failed', tried_at: ago(5) }], stored_clips: [{ clip_id: 'k', state: 'held', why_code: 'needs_check', why: 'zq' }] })
    expect(got.map(r => r.state)).toEqual(['held'])
  })
})

describe('CL12', () => {
  const code = fc.constantFrom<unknown>('waits_for_slot', 'needs_check', 'other', undefined, null, '', 7, {})
  const ending = fc.constantFrom(
    [', waits for its slot', true], [', waits for its slot.', true], [', Waits For Its Slot', true], [', waits for its slot  ', true],
    [', waits for its slot . ', true], [', waits for its turn', false], [' waits for its slot', false], [', waits for its slot today', false], ['', false]
  )
  it('CL12 held is planned by why_code, and by the ending of why only when there is no code', () => {
    fc.assert(fc.property(fc.constantFrom('held', 'held', 'ready', 'blocked'), code, ending, (state, why_code, [end, ends]) => {
      const why = `Held by hand: zq posts at noon${end}`
      const [r] = rows({ stored_clips: [{ clip_id: 'k', state, why_code, why }] })
      const noCode = typeof why_code !== 'string' || why_code === ''
      const planned = state === 'held' && (why_code === 'waits_for_slot' || (noCode && ends))
      expect(r.state).toBe(planned ? 'waiting' : state)
      if (planned && ends) expect(low(r.reason)).toBe('zq posts at noon')
      else expect(low(r.reason)).toBe(low(`zq posts at noon${end}`.trim()))
    }), { numRuns: 1500 })
  })
})

describe('OP11 needs_you', () => {
  const WORDS: Record<string, string> = { login_required: 'is signed out', security_check: 'is asked for a security check', action_blocked: 'was limited by the platform', zq_new: 'was stopped' }
  const SAME: Record<string, string[]> = { login_required: ['login_required'], security_check: ['captcha', 'challenge'], action_blocked: ['action_block'], zq_new: [] }
  const account = fc.constantFrom('zz_a', 'zz_b')
  const entry = fc.record({ account, code: fc.constantFrom(...Object.keys(WORDS)) })
  const block = fc.record({ account, kind: fc.constantFrom('login_required', 'captcha', 'challenge', 'action_block') })
  it('OP11 one entry per account and code, left out when a block already names it', () => {
    fc.assert(fc.property(fc.array(entry, { maxLength: 6 }), fc.array(block, { maxLength: 3 }), (needs_you, blocks) => {
      const base = toDesk({ time: ago(1), loop: { alive: true }, paused: false, muted: [], blocks } as RawStatus, NOW).needs.length
      const d = toDesk({ time: ago(1), loop: { alive: true }, paused: false, muted: [], blocks, needs_you } as RawStatus, NOW)
      const want = [...new Set(needs_you.filter(e => !blocks.some(b => b.account === e.account && SAME[e.code].includes(b.kind))).map(e => `${e.account} ${WORDS[e.code]}`))]
      expect(d.needs).toHaveLength(base + want.length)
      for (const w of want) expect(d.needs.filter(n => n.title.includes(w))).toHaveLength(1)
      expect(d.needsKnown).toBe(true)
    }), { numRuns: 800 })
  })
  it('OP11 known only when needs_you is a list of objects or is not sent', () => {
    const known = (needs_you: unknown) => toDesk({ time: ago(1), muted: [], blocks: [], needs_you } as RawStatus, NOW).needsKnown
    expect([known(undefined), known([]), known([{ account: 'a', code: 'x' }])]).toEqual([true, true, true])
    for (const bad of [null, [1], ['x'], [null]]) expect(known(bad)).toBe(false)
  })
})

describe('CA2 age of the budget', () => {
  const bot = (o: object) => ({ campaigns: [{ title: 'A', source: 'vyro', market_id: 'c1', ...o }] }) as RawStatus
  it('CA2 the age stands only beside a known budget of the bot', () => {
    const v = fc.constantFrom<number | null | undefined>(100, 0, null, undefined)
    fc.assert(fc.property(v, v, fc.constantFrom<unknown>(ago(180), null, undefined, '', 5, 'soon'), (total, spent, at) => {
      const [r] = campaignRows(bot({ budget_total: total, budget_spent: spent, budget_read_at: at }), [], NOW)
      const known = typeof total === 'number' && typeof spent === 'number'
      expect(r.budgetReadAt).toBe(known && at === ago(180) ? at : known && at === 'soon' ? r.budgetReadAt : null)
    }))
  })
  it('CA2 no age beside a budget that the app filled in', () => {
    const [r] = campaignRows(bot({ budget_read_at: ago(180) }), [campaign({ budget_remaining: 40 })], NOW)
    expect([r.budgetLeft, r.budgetReadAt]).toEqual([40, null])
  })
})

describe('CA3 byFigure', () => {
  const rate = fc.record({ usd: fc.constantFrom(1, 2, 3), need: fc.constantFrom<number | null>(null, 500, 9000) })
  it('CA3 platforms with the same figure are one group, the group of the first rate first, each platform once', () => {
    fc.assert(fc.property(fc.array(rate, { minLength: 1, maxLength: 4 }), list => {
      const rates = list.map((r, i) => ({ platform: `p${i}`, usd: r.usd, need: r.need, needExact: true }))
      for (const words of [(r: { usd: number | null }) => `$${r.usd}`, (r: { need?: number | null }) => String(r.need)]) {
        const got = byFigure(rates, words as never)
        const figures = [...new Set(rates.map(words as never))]
        expect(got.map(g => g.figure)).toEqual(figures)
        for (const g of got) expect(g.platforms).toEqual(rates.filter(r => (words as never as (x: typeof r) => string)(r) === g.figure).map(r => r.platform))
      }
    }))
  })
})

describe('CA14', () => {
  const source = fc.oneof(fc.integer({ min: 0, max: 60 }).map(live => ({ live })), fc.constantFrom<unknown>({ live: null }, {}, null, { live: -1 }, { live: '7' }))
  it('CA14 exact only when every source says its number; else only "at least", and only beyond what was sent', () => {
    fc.assert(fc.property(fc.array(source, { minLength: 1, maxLength: 4 }), fc.integer({ min: 0, max: 40 }), (list, n) => {
      const known = list.map(s => (s as { live?: unknown } | null)?.live).filter((v): v is number => typeof v === 'number' && v >= 0)
      const k = known.reduce((a, b) => a + b, 0)
      const sources = Object.fromEntries(list.map((s, i) => [`s${i}`, s]))
      const got = cutOff({ campaigns: Array.from({ length: n }, (_, i) => ({ title: `C${i}` })), sources } as RawStatus)
      expect(got).toEqual(k > n ? { sent: n, live: k, exact: known.length === list.length } : null)
    }), { numRuns: 1500 })
  })
  it('CA14 no list of campaigns or no source: no line', () => {
    for (const s of [{ sources: { a: { live: 9 } } }, { campaigns: null, sources: { a: { live: 9 } } }, { campaigns: [] }, { campaigns: [], sources: {} }, { campaigns: [], sources: null }]) expect(cutOff(s as never)).toBeNull()
  })
})

describe('RE2 order', () => {
  it('RE2 too few after enough; within each part most views first, unknown last, then most posts', () => {
    const arm = fc.record({ n: fc.integer({ min: 1, max: 12 }), v: fc.option(fc.constantFrom(0, 10, 500, 9000), { nil: null }) })
    fc.assert(fc.property(fc.array(arm, { minLength: 1, maxLength: 10 }), list => {
      const learned = list.map((a, i) => ({ dimension: 'caption_preset', arm: `g${i}`, n: a.n, views_mean: a.v }))
      const got = lessons({ research: { learned } } as RawStatus)![0].arms
      const want = [...list].sort((a, b) => Number(b.n >= 5) - Number(a.n >= 5) || (b.v ?? -1) - (a.v ?? -1) || b.n - a.n)
      expect(got.map(a => [a.n, a.value, a.enough])).toEqual(want.map(a => [a.n, a.v, a.n >= 5]))
    }), { numRuns: 1500 })
  })
})

describe('RE6', () => {
  const FALLBACK = 'The bot changed what it prefers'
  const say = (line: string, dimension?: string) => changeWords({ line, dimension })
  // dimension, lesson, the words of its "mix" line
  const lesson = fc.constantFrom(['campaign_group', 'Campaign', 'campaign group'], ['length_bucket', 'Length', 'clip length'], ['hook_archetype', 'Opening', 'hook style'], ['caption_preset', 'Caption style', 'caption style'])
  const group = fc.constantFrom(['campaign_group', 'Campaign', 'vyro:cpm', ['vyro', 'paid per view']], ['campaign_group', 'Campaign', 'contentrewards:cpm', ['content rewards', 'paid per view']], ['length_bucket', 'Length', '15-30', ['15 to 30 seconds']], ['caption_preset', 'Caption style', 'bold', ['bold']]) as fc.Arbitrary<[string, string, string, string[]]>
  const pre = fc.constantFrom('', 'Learning: ')
  const drawnAs = (got: string, start: string, said: string[], end: string) => {
    expect(got.startsWith(start)).toBe(true)
    expect(got.endsWith(end)).toBe(true)
    for (const w of said) expect(got.toLowerCase()).toContain(w)
    expect(got).not.toMatch(/\$|%|cpm|Learning|->/)
  }
  it('RE6 a changed priority of a campaign group', () => {
    const g = fc.constantFrom(['vyro:cpm', 'vyro'], ['clipster:cpm', 'clipster'])
    fc.assert(fc.property(pre, g, fc.integer({ min: 1, max: 300 }), fc.integer({ min: 1, max: 300 }), (p, [arm, name], a, b) => {
      const line = `${p}campaign group ${arm} priority x${(a / 100).toFixed(2)}->x${(b / 100).toFixed(2)}`
      const got = say(line, 'campaign_group')
      drawnAs(got.words, 'Campaign: ', [name, 'paid per view'], b > a ? ' is picked more often' : b < a ? ' is picked less often' : ' is picked as often as before')
      expect([got.raw, got.byPay]).toEqual([line, true])
    }))
  })
  it('RE6 a pool kept at its value', () => {
    fc.assert(fc.property(pre, lesson, fc.boolean(), (p, [d, name], withField) => {
      const line = `${p}pool for ${d} kept at previous value`
      expect(say(line, withField ? d : undefined)).toMatchObject({ words: `${name}: kept as before`, raw: line, byPay: false })
    }))
  })
  it('RE6 an advisory line', () => {
    fc.assert(fc.property(pre, fc.constantFrom('00-06', '12-18'), (p, g) => {
      const line = `${p}advisory only, ${g} posts`
      const got = say(line, 'hour_block')
      expect(got.words.startsWith('Time of day: ')).toBe(true)
      expect(got.words.endsWith(' looked best')).toBe(true)
      expect([got.raw, got.byPay]).toEqual([line, true])
    }))
  })
  it('RE6 a named best group, also one with a colon', () => {
    fc.assert(fc.property(pre, group, fc.integer({ min: 1, max: 99 }), fc.boolean(), (p, [d, name, g, said], share, withField) => {
      const mix = ({ campaign_group: 'campaign group', length_bucket: 'clip length', caption_preset: 'caption style' } as Record<string, string>)[d]
      const line = `${p}${mix} mix (best ${g}: ${share}% share, est $4.20)`
      const got = say(line, withField ? d : undefined)
      drawnAs(got.words, `${name}: `, said, ' looked best')
      expect([got.raw, got.byPay]).toEqual([line, true])
    }), { numRuns: 600 })
  })
  it('RE6 a mix without a best', () => {
    fc.assert(fc.property(pre, lesson, fc.boolean(), (p, [d, name, mix], withField) => {
      const line = `${p}${mix} mix 40% -> 60%`
      expect(say(line, withField ? d : undefined)).toMatchObject({ words: `${name}: the mix changed`, raw: line, byPay: false })
    }))
  })
  it('RE6 paused, started, started over', () => {
    for (const p of ['', 'Learning: ']) {
      for (const [sent, words] of [['paused: 3 of 20 posts', 'Learning paused: too few posts yet'], ['active after 20 posts', 'Learning started'], ['reset by the owner, $0.00', 'Learning started over']]) {
        expect(say(p + sent, 'caption_preset')).toMatchObject({ words, raw: p + sent, byPay: false })
      }
    }
  })
  it('RE6 k from "over k posts", "k posts vs" and the last "k posts)."', () => {
    fc.assert(fc.property(fc.integer({ min: 1, max: 99 }), k => {
      expect(say(`campaign group vyro:cpm priority x1.00->x1.20 over ${k} posts`, 'campaign_group').n).toBe(k)
      expect(say(`advisory only, 12-18 posts (${k} posts vs 4)`, 'hour_block').n).toBe(k)
      expect(say(`caption style mix (best bold: 40% share, ${k} posts).`, 'caption_preset').n).toBe(k)
      expect(say('caption style mix (best bold: 40% share)', 'caption_preset').n).toBeNull()
    }))
  })
  it('RE6 a line nobody has seen before is one general sentence, its text kept only as sent', () => {
    const odd = fc.stringMatching(/^[zqxj0-9 $%.:()>*_-]{0,30}$/)
    fc.assert(fc.property(pre, odd, fc.constantFrom(undefined, 'caption_preset', 'zz_new', 5 as never, null as never), (p, s, d) => {
      const line = `${p}zq ${s}`.trim()
      expect(say(line, d)).toMatchObject({ words: FALLBACK, raw: line, byPay: false })
    }), { numRuns: 800 })
  })
  it('RE6 when neither the field nor the line names a lesson, the general sentence', () => {
    expect(say('zq (best q: 40% share)').words).toBe(FALLBACK)
  })
})
