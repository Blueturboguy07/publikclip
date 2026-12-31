// @vitest-environment jsdom
// The rules as worded with 6a324ad, on the screens: OP10, OP11, OP16, OP22, CA2, CA3, CA14, CL9, CL12, OS6, RE2, RE6.
import { readFileSync } from 'node:fs'
import { act, cleanup, fireEvent, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as fc from 'fast-check'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/api', async o => ({ ...(await o<object>()), api: (await import('./fakes')).fakeApi }))
vi.mock('../src/desk/source', async () => {
  const f = await import('./fakes')
  return { readDesk: () => f.bot.read(), openLink: (u: string) => f.bot.open(u) }
})
vi.mock('@tauri-apps/api/event', () => ({ listen: async () => () => {} }))

import type { RawStatus } from '../src/desk/types'
import { bot, ok, resetFakes } from './fakes'
import { show } from './harness'
import { junk } from './make'
import { world } from './world'
import { card, cardNames, closeDetails, openDetails } from './cards'

beforeEach(() => { resetFakes(); localStorage.clear() })
afterEach(() => { cleanup(); document.head.querySelectorAll('style').forEach(s => s.remove()) })

type Name = 'home' | 'clips' | 'campaigns' | 'research'
const loaded = async (name: Name, s: RawStatus) => {
  bot.read.mockResolvedValue(ok(s))
  const r = show(name)
  await screen.findByText(/Bot reported/)
  await act(async () => { await new Promise(res => setTimeout(res, 30)) })
  return r
}
const tones: Record<string, string> = { dim: 'rgb(1, 1, 1)', green: 'rgb(2, 2, 2)', red: 'rgb(3, 3, 3)', amber: 'rgb(4, 4, 4)' }
const style = (sheet = 'src/desk/desk.css') => {
  const el = document.createElement('style')
  el.textContent = readFileSync(sheet, 'utf8').replace(/var\(--(dim|green|red|amber)\)/g, (_, n) => tones[n])
  document.head.append(el)
}
const at = (min: number) => new Date(Date.now() - min * 60_000).toISOString()
const dialog = () => document.querySelector<HTMLDialogElement>('dialog[open]')
const summary = (name: string) => card(name).querySelector<HTMLElement>('.dk-clip-summary > *')!
const view = (name: string) => openDetails(userEvent.setup(), name)
const click = (el: Element) => userEvent.setup().click(el)
const chip = (name: RegExp) => within(screen.getByRole('group', { name: 'State' })).getByRole('button', { name })
/** what is on the page when "Technical details" stay closed */
const plain = (el: Element = document.body) => {
  const copy = el.cloneNode(true) as HTMLElement
  copy.querySelectorAll('details').forEach(d => d.remove())
  return copy.textContent!
}

const posting = (list: object[], more: object = {}): RawStatus => {
  const posts = list.map((o, i) => ({ id: i + 1, account: 'zz_alpha', platform: 'youtube', title: `Made title ${i + 1}`, posted_at: at(100 + i), views: 10 + i, ...o }))
  return { ...world(), posts, recent_posts: posts, stored_clips: [], post_plan: [{ account: 'zz_alpha' }], ...more } as RawStatus
}

describe('OP22 on the screens', () => {
  const list = [
    { unpaid: true, campaign: 'Made Up Show', submission: 'none' },
    { unpaid: true, submission: 'not needed' },
    { unpaid: true, status: 'failed', posted_at: undefined, tried_at: at(200) },
    { campaign: 'Made Up Show', submission: 'rejected' }
  ]
  it('OP22 says "Not paid, grows the channel", never "No campaign" or "Not submitted", with no warning colour', async () => {
    style()
    style('src/desk/ux-b.css')
    await loaded('clips', posting(list))
    for (const t of ['Made title 1', 'Made title 2']) {
      // a card with read views shows the views; the state stands in its details
      expect(card(t).textContent).not.toMatch(/No campaign|Not submitted|Made Up Show/)
      expect([tones.red, tones.amber]).not.toContain(getComputedStyle(summary(t)).color)
      const d = await view(t)
      expect(d.textContent).toContain('Not paid, grows the channel')
      expect(d.textContent).not.toMatch(/No campaign|Not submitted|Made Up Show/)
      expect([tones.red, tones.amber]).not.toContain(getComputedStyle(d.querySelector('.dk-state')!).color)
      await closeDetails(userEvent.setup())
    }
    expect(getComputedStyle(summary('Made title 4')).color).toBe(tones.red)
  })
  it('OP22 CL9 unpaid rows are in All only; a failed one is a problem and its dialog says it is unpaid', async () => {
    await loaded('clips', posting(list))
    for (const name of ['Ready', 'Waiting', 'Held', 'Pending', 'Approved', 'Paid']) expect(chip(new RegExp(`^${name}`)).textContent).toMatch(/\D0$/)
    await click(chip(/^Problems/))
    expect(cardNames().sort()).toEqual(['Made title 3', 'Made title 4'])
    const d = await view('Made title 3')
    expect(d.textContent).toContain('Posting failed')
    expect(d.textContent).toContain('Not paid, grows the channel')
  })
  it('OP22 Home shows no campaign for an unpaid post', async () => {
    await loaded('home', posting([list[0]]))
    const tile = document.querySelector('.dk-tile')!
    expect(tile.textContent).toContain('Not paid, grows the channel')
    expect(tile.textContent).not.toContain('Made Up Show')
  })
})

describe('OP16 tried', () => {
  it('OP16 a failed post says "Tried" with the age of tried_at, never "Posted"', async () => {
    for (const times of [{ posted_at: undefined, tried_at: at(185) }, { posted_at: at(185), tried_at: at(185) }]) {
      cleanup()
      await loaded('clips', posting([{ status: 'failed', failure_code: 'copyright', ...times }]))
      // the card carries the date of the try, the details its age
      const day = new Date(at(185)).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' })
      expect(card('Made title 1').querySelector('time')!.textContent).toBe(day)
      const d = await view('Made title 1')
      expect(d.textContent).toContain('Tried')
      expect(d.textContent).toMatch(/3 h/)
      expect(d.textContent).not.toContain('Posted')
      expect(d.textContent).toContain('Stopped because of a copyright notice')
    }
  })
})

describe('CL12 on the screen', () => {
  const stored = (o: object) => posting([], { stored_clips: [{ clip_id: 'h', title: 'Waits its turn', account: 'zz_alpha', platform: 'youtube', state: 'held', ...o }] })
  it('CL12 a planned clip is "Waiting for its slot", under its own filter, and no warning', async () => {
    style()
    style('src/desk/ux-b.css')
    await loaded('clips', stored({ why_code: 'waits_for_slot', why: 'zq noon, waits for its slot' }))
    expect(summary('Waits its turn').textContent).toContain('Waiting for its slot')
    expect([tones.red, tones.amber]).not.toContain(getComputedStyle(summary('Waits its turn')).color)
    expect(chip(/^Held/).textContent).toMatch(/\D0$/)
    await click(chip(/^Waiting/))
    expect(cardNames()).toEqual(['Waits its turn'])
    expect(document.body.textContent).not.toContain('waits_for_slot')
  })
  it('CL12 the dialog says "Held" with the age of held_at only when it can be read; a code is never drawn', async () => {
    for (const why_code of ['waits_for_slot', 'zq_code']) {
      for (const [held_at, age] of [[at(185), true], ['soon', false], [null, false], [7, false]] as const) {
        cleanup()
        await loaded('clips', stored({ why_code, why: 'zq why', held_at }))
        const d = await view('Waits its turn')
        const fact = [...d.querySelectorAll('dt')].find(t => t.textContent === 'Held')
        if (age) expect(fact!.parentElement!.textContent).toMatch(/3 h/)
        else expect(fact?.parentElement!.textContent ?? '').not.toMatch(/\d|Invalid|NaN/)
        expect(document.body.textContent).not.toContain(why_code)
      }
    }
  })
})

describe('OP10 no clip for the slot', () => {
  it('OP10 only that there is no clip and why: no time, no "Due now", no clip', async () => {
    for (const next_slot_at of [at(90), at(-90), null]) {
      cleanup()
      const s = world()
      s.post_plan = [{ account: 'zz_alpha', platform: 'youtube', reason: 'no eligible clip: zq every clip is held', next_slot_at, clip_title: 'Zq Some Clip' }]
      s.posts = []
      s.recent_posts = []
      s.stored_clips = []
      await loaded('home', s)
      const lane = screen.getAllByText('zz_alpha')[0].closest('[data-account-id], li')!
      expect(lane.textContent).toContain('zq every clip is held')
      expect(lane.textContent).toMatch(/no (eligible )?clip/i)
      expect(lane.textContent).not.toMatch(/Due now|Zq Some Clip|\d:\d\d|tomorrow|today at/i)
    }
  })
})

describe('OP11 on the screen', () => {
  const needs = (needs_you: unknown) => ({ ...world(), needs_you }) as RawStatus
  it('OP11 an entry names the account, what stopped and since when; a code is not drawn', async () => {
    await loaded('home', needs([{ account: 'zz_alpha', platform: 'youtube', code: 'login_required', since: at(185) }, { account: 'zz_beta', code: 'zq_new', since: 'soon' }]))
    const text = document.body.textContent!
    expect(text).toMatch(/zz_alpha[^.]*is signed out/)
    expect(text).toMatch(/zz_beta[^.]*was stopped/)
    expect(screen.getByText(/is signed out/).closest('li')!.textContent).toMatch(/3 h|\d:\d\d|ago|since/i)
    expect(plain()).not.toMatch(/zq_new|login_required|Invalid|NaN/)
  })
  it('OP11 an unread list is Unknown, not "Nothing right now"; an older bot without it says nothing', async () => {
    await loaded('home', needs(null))
    expect(document.body.textContent).not.toContain('Nothing right now')
    cleanup()
    await loaded('home', needs(undefined))
    expect(document.body.textContent).toContain('Nothing right now')
  })
})

describe('OS6 without an address of a picture', () => {
  const two = () => posting([{ url: 'https://youtu.be/madeupvid01' }, { url: undefined }])
  it('OS6 a card asks for a picture only with an address; without one, or when it cannot be loaded, a sign stands', async () => {
    await loaded('clips', two())
    const img = card('Made title 1').querySelector('img')!
    expect(card('Made title 2').querySelector('img')).toBeNull()
    expect(card('Made title 2').querySelector('.dk-thumb svg')).not.toBeNull()
    fireEvent.error(img)
    for (let i = 0; i < 3 && card('Made title 1').querySelector('img'); i++) fireEvent.error(card('Made title 1').querySelector('img')!)
    expect(card('Made title 1').querySelector('img')).toBeNull()
    expect(card('Made title 1').querySelector('.dk-thumb svg')).not.toBeNull()
  })
  it('OS6 a post on Home without an address shows no picture and no sign', async () => {
    await loaded('home', two())
    const tiles = [...document.querySelectorAll('.dk-tile')]
    // the newest post stands last
    expect(tiles[1].querySelector('img')).not.toBeNull()
    expect(tiles[0].querySelector('img, .dk-thumb, svg:not(.dk-meter)')).toBeNull()
  })
})

const listed = (o: object, more: object = {}): RawStatus => ({ ...world(), campaigns: [{ title: 'Two Needs', source: 'vyro', status: 'joined', ...o }], ...more })
const campaignRow = () => screen.getByText('Two Needs').closest('li')!
const column = (i: number) => campaignRow().querySelectorAll<HTMLElement>('.dk-row-num')[i]
const flat = (el: Element) => el.textContent!.replace(/\u00a0/g, ' ')

/** the smallest element that holds this figure with its platforms */
const group = (col: Element, figure: string, platform: string) =>
  [...col.querySelectorAll<HTMLElement>('*')].filter(e => flat(e).includes(figure) && flat(e).includes(platform)).sort((x, y) => flat(x).length - flat(y).length)[0]

describe('CA3 on the list', () => {
  it('CA3 every group has its own line in the same form: the figure first, its platforms beside it, first rate first', async () => {
    await loaded('campaigns', listed({ cpm: { youtube: 3, tiktok: 3, instagram: 0.75 }, need: { youtube: 500, tiktok: 500, instagram: 9000 } }))
    for (const [i, one, two] of [[0, '$3.00', '$0.75'], [1, '500', '9,000']] as const) {
      const col = column(i)
      const a = group(col, one, 'TikTok')
      const b = group(col, two, 'Instagram')
      expect(flat(a)).toContain('YouTube')
      expect(flat(a)).not.toContain(two)
      expect(flat(b)).not.toContain(one)
      expect(flat(a).indexOf(one)).toBeLessThan(flat(a).indexOf('YouTube'))
      expect(flat(b).indexOf(two)).toBeLessThan(flat(b).indexOf('Instagram'))
      expect(flat(col).indexOf(one)).toBeLessThan(flat(col).indexOf(two))
      // same form and size
      expect(b.className).toBe(a.className)
      expect([...b.children].map(e => [e.tagName, e.className])).toEqual([...a.children].map(e => [e.tagName, e.className]))
    }
  })
  it('CA3 one needed number for all platforms names none; an unknown one says on which', async () => {
    await loaded('campaigns', listed({ cpm: { youtube: 3, tiktok: 2 }, need: { youtube: 500, tiktok: 500 } }))
    expect(flat(column(1))).toContain('500')
    expect(flat(column(1))).not.toMatch(/YouTube|TikTok/)
    cleanup()
    await loaded('campaigns', listed({ cpm: { youtube: 3, tiktok: 2 }, need: { youtube: null, tiktok: 500 } }))
    const unknown = group(column(1), 'Unknown', 'YouTube')
    expect(flat(unknown)).toMatch(/^Unknown\s*YouTube$/)
    expect(flat(column(1))).not.toMatch(/Unknown on/)
  })
  it('CA3 a platform without a rate is left out of the pay, not of the needed views', async () => {
    await loaded('campaigns', listed({ cpm: { youtube: 3 }, platforms: ['youtube', 'tiktok'], need: { youtube: 500, tiktok: 700 } }))
    expect(flat(column(0))).not.toContain('TikTok')
    expect(flat(group(column(1), '700', 'TikTok'))).toMatch(/^700\s*TikTok$/)
  })
  it('CA3 platforms never stand below their figure: the line does not wrap between the two, only within the platforms', async () => {
    style()
    await loaded('campaigns', listed({ cpm: { youtube: 3, instagram: 0.75 }, need: { youtube: 500, instagram: 9000 } }))
    for (const [i, figure] of [[0, '$0.75'], [1, '9,000']] as const) {
      const line = group(column(i), figure, 'Instagram')
      const s = getComputedStyle(line)
      expect(['flex', 'grid', 'inline-flex', 'inline-grid'].includes(s.display) || s.whiteSpace === 'nowrap').toBe(true)
      expect(s.flexWrap).not.toBe('wrap')
      // a grid has a column beside the figure for the platforms
      if (s.display.endsWith('grid')) expect(s.gridTemplateColumns.trim()).toMatch(/^auto\s+\S/)
    }
  })
})

describe('CA2 age of the budget on the screen', () => {
  const all = async (o: object) => {
    cleanup()
    await loaded('campaigns', listed({ cpm: { youtube: 1 }, ...o }))
    const inRow = campaignRow().textContent!
    await click(campaignRow().querySelector('button')!)
    return inRow + (dialog()?.textContent ?? '')
  }
  it('CA2 "read ... ago" beside a known budget left, and not without one', async () => {
    expect(await all({ budget_total: 100, budget_spent: 40, budget_read_at: at(185) })).toMatch(/read 3 h[^]*ago|read 3 hours ago/)
    expect(await all({ budget_total: 100, budget_read_at: at(185) })).not.toMatch(/read \d/)
    expect(await all({ budget_total: 100, budget_spent: 40 })).not.toMatch(/read \d|read Unknown/)
  })
})

describe('CA14 on the list', () => {
  const s = (sources: object) => ({ ...world(), sources }) as RawStatus
  const line = (c: HTMLElement) => [...c.querySelectorAll('p')].map(p => p.textContent!).find(t => /campaigns|at least/i.test(t) && /\d/.test(t)) ?? ''
  it('CA14 an unknown source: "4 of at least 60", never an exact total; nothing when the known part is not larger', async () => {
    let r = await loaded('campaigns', s({ vyro: { live: 60 }, clipster: { live: null } }))
    expect(line(r.container)).toMatch(/4[^0-9]*of at least 60/)
    cleanup()
    r = await loaded('campaigns', s({ vyro: { live: 3 }, clipster: {} }))
    expect(line(r.container)).toBe('')
    cleanup()
    r = await loaded('campaigns', s({ vyro: { live: 60 }, clipster: { live: 3 } }))
    expect(line(r.container)).toMatch(/63/)
    expect(line(r.container)).not.toContain('at least')
  })
})

const research = (o: object): RawStatus => ({ ...world(), research: { learned: [], references: [], ...o } })
const lesson = (title: string) => screen.getByRole('heading', { name: title }).parentElement!
const barWidth = (el: Element) => parseFloat(el.querySelector('.dk-meter rect:not(.dk-meter-all)')?.getAttribute('width') ?? '0')

describe('RE2 bars', () => {
  it('RE2 measured against the largest group drawn, also one with too few posts; no percentage', async () => {
    await loaded('research', research({ learned: [
      { dimension: 'caption_preset', arm: 'steady', n: 9, views_mean: 200, share: 0.9 },
      { dimension: 'caption_preset', arm: 'lucky', n: 1, views_mean: 800 }
    ] }))
    const items = [...lesson('Caption style').querySelectorAll('li')]
    expect(items.map(barWidth)).toEqual([25, 100])
    expect(lesson('Caption style').textContent).not.toMatch(/%|\$/)
  })
})

describe('RE6 on the screen', () => {
  const changed = (line: unknown, n_obs: unknown, dimension: unknown = 'caption_preset') =>
    loaded('research', research({ changes: [{ ts: at(185), dimension, line, n_obs }] as never }))
  const item = () => screen.getByText('Technical details').closest('li')!
  it('RE6 the sentence, "by estimated pay", "k of n posts", the age; the line only behind Technical details', async () => {
    const forms = [
      ['Learning: caption style mix (best bold: 61% of est $4.20 over 7 posts)', '7 of 17 posts', false],
      ['Learning: caption style mix (best bold: 61% share, 3 posts).', '3 of 17 posts', true],
      ['Learning: caption style mix (best bold: 61% share)', '17 posts', false]
    ] as const
    for (const [line, count, few] of forms) {
      cleanup()
      await changed(line, 17)
      const details = screen.getByText('Technical details').closest('details')!
      expect(details.open).toBe(false)
      expect(details.textContent).toContain(line)
      const shown = plain(item())
      expect(shown.toLowerCase()).toContain('caption style: bold looked best')
      expect(shown).toContain('by estimated pay')
      expect(shown).toContain(count)
      if (!count.includes(' of ')) expect(shown).not.toContain(' of 17')
      expect(shown.includes('too few')).toBe(few)
      expect(shown).toMatch(/3 h/)
      expect(shown).not.toMatch(/\$|%|Learning:|vs/)
    }
  })
  it('RE6 "k posts vs" names the posts of the group', async () => {
    await changed('Learning: caption style mix (best bold: 7 posts vs 10, $4.20)', 17)
    expect(plain(item())).toContain('7 of 17 posts')
  })
  it('RE6 OP2 a number of posts of the wrong kind is never drawn as NaN', async () => {
    for (const n_obs of ['many', {}, [1, 2]]) {
      cleanup()
      await changed('zq a line', n_obs)
      expect(plain()).not.toMatch(/NaN|\[object/)
    }
  })
  it('RE6 a line nobody can read: one general sentence, the raw text only behind Technical details', async () => {
    const odd = fc.stringMatching(/^[zqxj$%>()]{1,20}$/)
    await fc.assert(fc.asyncProperty(odd, fc.constantFrom('', 'Learning: '), async (s, p) => {
      cleanup()
      const line = `${p}QQ${s}QQ`
      await changed(line, 4)
      expect(plain()).toContain('The bot changed what it prefers')
      expect(plain()).not.toContain(`QQ${s}QQ`)
      expect(plain(item())).not.toContain('by estimated pay')
      expect(screen.getByText('Technical details').closest('details')!.textContent).toContain(line)
    }), { numRuns: 15 })
  }, 60_000)
})

describe('RE7 on the screen', () => {
  const change = (line: string, ts: unknown, dimension?: string, n_obs: unknown = 9) => ({ line, ts, dimension, n_obs })
  const list = [
    change('Learning: caption style mix (best oldest: 40% share, 8 posts).', at(900), 'caption_preset'),
    change('Learning: caption style mix (best newest: 40% share, 2 posts).', at(100), 'caption_preset'),
    change('Learning: clip length mix 40% -> 60%', at(300), 'length_bucket'),
    change('Learning: paused: 3 of 20 posts', at(700)),
    change('Learning: active after 20 posts', at(200)),
    change('zq unheard of one', at(600)),
    change('zq unheard of two', at(400)),
    change('Learning: hook style mix 1% -> 2%', 'soon', 'hook_archetype'),
    change('zq unheard of three', null)
  ]
  const lines = (els: Iterable<Element>) => [...els].map(li => li.querySelector('details')!.textContent!.replace('Technical details', '').trim())
  const all = () => [...document.querySelectorAll('li')].filter(li => li.querySelector('details') && !li.querySelector('li'))
    const open = (order = list) => loaded('research', research({ changes: order as never }))
  const want = {
    shown: ['caption style mix (best newest', 'active after', 'clip length', 'zq unheard of two', 'hook style'],
    hidden: ['zq unheard of one', 'paused', 'caption style mix (best oldest', 'zq unheard of three']
  }
  it('RE7 the newest of each topic stands open, the rest behind "Earlier, k", closed at first, both newest first', async () => {
    await open()
    const control = screen.getByText(/^Earlier/)
    expect(control.textContent).toBe('Earlier, 4')
    const box = control.closest('details')!
    expect(box.open).toBe(false)
    const hidden = lines(all().filter(li => box.contains(li)))
    const shown = lines(all().filter(li => !box.contains(li)))
    expect(shown).toHaveLength(want.shown.length)
    want.shown.forEach((w, i) => expect(shown[i]).toContain(w))
    expect(hidden).toHaveLength(want.hidden.length)
    want.hidden.forEach((w, i) => expect(hidden[i]).toContain(w))
    await click(control)
    expect(box.open).toBe(true)
  })
  it('RE7 RE6 a newest line with too few posts stays grey in the open list', async () => {
    style()
    await open()
    const newest = all().find(li => li.querySelector('details')!.textContent!.includes('best newest'))!
    expect(newest.textContent).toContain('too few')
    const marked = [newest, ...newest.querySelectorAll<HTMLElement>('*')].some(e => getComputedStyle(e).color === tones.dim && e.textContent!.includes('Newest'))
    expect(marked).toBe(true)
    expect(plain()).not.toContain('oldest: 40')
  })
  it('RE7 one line per topic and nothing older: no control', async () => {
    await open([list[1], list[2]])
    expect(screen.queryByText(/^Earlier/)).toBeNull()
    expect(all()).toHaveLength(2)
  })
  it('RE7 equal times: the order sent decides', async () => {
    const t = at(50)
    await open([change('zq tie first', t), change('zq tie second', t)])
    const box = screen.getByText(/^Earlier/).closest('details')!
    expect(lines(all().filter(li => !box.contains(li)))).toEqual(['zq tie first'])
    expect(lines(all().filter(li => box.contains(li)))).toEqual(['zq tie second'])
  })
  it('RE7 no line is left out, however many; one open line per topic', async () => {
    const topic = fc.constantFrom(['caption style mix 1% -> 2%', 'caption_preset'], ['clip length mix 1% -> 2%', 'length_bucket'], ['paused', undefined], ['reset', undefined], ['zq other', undefined])
    const item = fc.tuple(topic, fc.integer({ min: 1, max: 5000 }))
    await fc.assert(fc.asyncProperty(fc.array(item, { minLength: 1, maxLength: 9 }), async made => {
      cleanup()
      const sent = made.map(([[line, dimension], min], i) => change(`Learning: ${line} #${i}`, at(min), dimension))
      await loaded('research', research({ changes: sent as never }))
      expect(all()).toHaveLength(sent.length)
      const key = (i: number) => made[i][0][1] ?? (made[i][0][0] === 'zq other' ? 'other' : 'learning')
      const newest = [...made.keys()].sort((a, b) => made[a][1] - made[b][1] || a - b)
      const open = newest.filter((i, at_) => newest.findIndex(j => key(j) === key(i)) === at_)
      const rest = newest.filter(i => !open.includes(i))
      const box = screen.queryByText(/^Earlier/)?.closest('details')
      const num = (els: Element[]) => lines(els).map(l => Number(l.split('#')[1]))
      expect(num(all().filter(li => !box?.contains(li)))).toEqual(open)
      expect(num(all().filter(li => !!box?.contains(li)))).toEqual(rest)
      if (rest.length) expect(screen.getByText(/^Earlier/).textContent).toBe(`Earlier, ${rest.length}`)
      else expect(box).toBeUndefined()
    }), { numRuns: 40 })
  }, 90_000)
})

describe('new fields of the wrong kind', () => {
  const v = fc.oneof(junk, fc.constantFrom<unknown>([null], [1, 'x'], { a: 1 }, 'zq', new Date(0).toISOString()))
  const doc = fc.record({ a: v, b: v, c: v, d: v, e: v, f: v, g: v, h: v })
  // the bot sends JSON: what arrives is what survives it
  const make = (doc: Record<string, unknown>): RawStatus => {
    const { a, b, c, d, e, f, g, h } = JSON.parse(JSON.stringify(doc))
    const posts = [{ id: 1, account: 'zz_alpha', platform: 'youtube', title: 'Zq', status: 'failed', unpaid: a, tried_at: b, failure_code: c }, { id: 2, account: 'zz_alpha', platform: 'youtube', unpaid: b, views: 1, posted_at: at(9), tried_at: a }]
    return JSON.parse(JSON.stringify({
      ...world(), posts, recent_posts: posts,
      stored_clips: [{ clip_id: 'k', title: 'Zq stored', state: 'held', why_code: d, held_at: e, why: f }],
      needs_you: e === 'zq' ? [{ account: a, code: b, since: c, platform: d }] : e,
      sources: f === 'zq' ? { x: g, y: { live: h } } : f,
      campaigns: [{ title: 'Two Needs', source: 'vyro', cpm: { youtube: 1 }, budget_total: 9, budget_spent: 1, budget_read_at: g }],
      research: { learned: [{ dimension: 'caption_preset', arm: 'x', n: 5, views_mean: h, share: a }], references: [], changes: [{ ts: b, dimension: c, line: d, n_obs: typeof e === 'number' ? e : undefined }, { line: 'zq', ts: g }] }
    })) as RawStatus
  }
  it.each(['home', 'clips', 'campaigns', 'research'] as const)('OP2 %s is drawn whatever the new fields hold', async name => {
    await fc.assert(fc.asyncProperty(doc, async d => {
      cleanup()
      const { container } = await loaded(name, make(d))
      expect(container.querySelector('main')).not.toBeNull()
      expect(plain()).not.toMatch(/NaN|\[object|Invalid Date|undefined|Infinity/)
    }), { numRuns: 60 })
  }, 90_000)
})
