// @vitest-environment jsdom
// OS6 and OS10 pictures, CA13 in the dialog, CA13 submit wording, the new texts.
import { act, cleanup, fireEvent, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/api', async o => ({ ...(await o<object>()), api: (await import('./fakes')).fakeApi }))
vi.mock('../src/desk/source', async () => {
  const f = await import('./fakes')
  return { readDesk: () => f.bot.read(), openLink: (u: string) => f.bot.open(u) }
})
vi.mock('@tauri-apps/api/event', () => ({ listen: async () => () => {} }))

import type { RawStatus } from '../src/desk/types'
import { answers, bot, calls, ok, resetFakes } from './fakes'
import { show } from './harness'
import { campaign, suggestion } from './make'
import { world } from './world'
import { card } from './cards'

beforeEach(() => { resetFakes(); localStorage.clear() })
afterEach(() => cleanup())

type Name = 'home' | 'clips' | 'campaigns' | 'research'
const settled = () => act(async () => { await new Promise(r => setTimeout(r, 100)) })
const open = async (name: Name, s: RawStatus = world()) => {
  bot.read.mockResolvedValue(ok(s))
  const r = show(name)
  await screen.findByText(/Bot reported/)
  await settled()
  return r
}
const body = () => document.body.textContent!
const dialog = () => document.querySelector<HTMLDialogElement>('dialog[open]')!
const at = (min: number) => new Date(Date.now() - min * 60_000).toISOString()

const ID = 'madeupVID01'
const withPost = (url: string, platform = 'youtube') => {
  const s = world()
  s.posts = [{ id: 1, account: 'zz_alpha', platform, url, title: 'Pic clip', submission: 'submitted', posted_at: at(5), views: 7 }]
  s.recent_posts = s.posts
  s.stored_clips = []
  return s
}
const holder = async (url: string, platform?: string) => {
  await open('clips', withPost(url, platform))
  return card('Pic clip').querySelector<HTMLElement>('.dk-thumb')!
}
const img = (h: HTMLElement) => h.querySelector('img')
const sign = (h: HTMLElement) => h.querySelector('svg')
const loads = (h: HTMLElement, width: number, height: number) => {
  const i = img(h)!
  Object.defineProperty(i, 'naturalWidth', { value: width, configurable: true })
  Object.defineProperty(i, 'naturalHeight', { value: height, configurable: true })
  fireEvent.load(i)
}

describe('OS6 OS10 pictures', () => {
  const upright = `https://i.ytimg.com/vi/${ID}/oardefault.jpg`
  const always = `https://i.ytimg.com/vi/${ID}/hqdefault.jpg`
  it('OS6 the platform sign stands until a real picture has loaded', async () => {
    const h = await holder(`https://youtu.be/${ID}`)
    expect(img(h)!.getAttribute('src')).toBe(upright)
    expect(sign(h)).not.toBeNull()
    loads(h, 720, 1280)
    expect(sign(h)).toBeNull()
    expect(img(h)!.getAttribute('src')).toBe(upright)
  })
  it.each(['blank', 'error'])('OS10 no upright picture (%s): the other one is tried, then the sign stays', async how => {
    const h = await holder(`https://youtu.be/${ID}`)
    const fail = () => how === 'blank' ? loads(h, 120, 90) : fireEvent.error(img(h)!)
    fail()
    expect(img(h)!.getAttribute('src')).toBe(always)
    expect(sign(h)).not.toBeNull()
    fail()
    expect(img(h)).toBeNull()
    expect(sign(h)).not.toBeNull()
  })
  it('OS10 the second picture is shown when it is a real one', async () => {
    const h = await holder(`https://youtu.be/${ID}`)
    loads(h, 120, 90)
    loads(h, 480, 360)
    expect(img(h)!.getAttribute('src')).toBe(always)
    expect(sign(h)).toBeNull()
  })
  it('OS10 only YouTube\'s own blank size counts as none; a near size is a picture', async () => {
    const h = await holder(`https://youtu.be/${ID}`)
    loads(h, 120, 91)
    expect(sign(h)).toBeNull()
  })
  it.each([
    ['https://www.instagram.com/reel/madeupREEL1/', 'instagram'],
    [`https://youtube.com.evil.example/shorts/${ID}`, 'youtube'],
    ['https://youtu.be/tooShort', 'youtube']
  ])('OS10 %s draws the sign and asks no one for a picture', async (url, platform) => {
    const h = await holder(url, platform)
    expect(img(h)).toBeNull()
    expect(sign(h)).not.toBeNull()
  })
})

const openCampaign = async (title: string, s: RawStatus) => {
  const { container } = await open('campaigns', s)
  const row = [...container.querySelectorAll<HTMLElement>('ul.dk-rows > li')].find(r => r.textContent!.includes(title))!
  // UX53: campaign rows also render Skip/Work on buttons; click the row's main open button
  await userEvent.setup().click(row.querySelector<HTMLButtonElement>('button.dk-row-main') ?? within(row).getAllByRole('button')[0])
  return row
}

describe('CA13 in the dialog', () => {
  it('CA13 unknown codes are only under Technical details, as the bot wrote them; known ones are words', async () => {
    const s = world()
    Object.assign(s.campaigns![0], { status: 'gated', gated_why: 'zz_odd_gate, campaign_ended', warnings: 'zz_odd_warn', rejects: 'zz_odd_check 2' })
    const row = await openCampaign('Made Up Show', s)
    expect(row.textContent).not.toMatch(/zz|Reason unknown/i)
    const details = within(dialog()).getByText('Technical details').closest('details')!
    expect(details.open).toBe(false)
    for (const code of ['zz_odd_gate', 'zz_odd_warn', 'zz_odd_check']) expect(details.textContent).toContain(code)
    const outside = dialog().textContent!.replace(details.textContent!, '')
    expect(outside).not.toMatch(/zz|campaign_ended/i)
  })
  it('CA13 a campaign with nothing unknown has no Technical details', async () => {
    await openCampaign('Made Up Show', world())
    expect(dialog().textContent).not.toContain('Technical details')
  })
})

describe('submit wording', () => {
  it('OS1 CA13 a post is submitted from the dialog, and every word for it is "submit"', async () => {
    answers.marketplaceCampaigns = { ok: true, counts: { total: 1, contentrewards: 0, clipster: 0, vyro: 1, beast_games: 0 }, campaigns: [campaign({ title: 'Made Up Show' })] }
    answers.marketplaceSubmitUrl = { ok: true, status: 'pending' }
    await openCampaign('Made Up Show', world())
    const user = userEvent.setup()
    await user.type(within(dialog()).getByLabelText('Submit a post'), 'https://www.youtube.com/shorts/madeupVID01')
    await user.click(within(dialog()).getByRole('button', { name: 'Submit' }))
    await settled()
    expect(calls.filter(c => c === 'marketplaceSubmitUrl')).toHaveLength(1)
    expect(body()).toMatch(/Submitted to Vyro/)
    expect(body()).not.toMatch(/\bhand(ed|ing)? ?in\b/i)
  })
  it('OP11 CA13 Home and Clips say submit, never hand in', async () => {
    const s = world()
    s.paused = true
    s.muted = [{ lane: 'submit', status: 'needs_owner', on_purpose: false, sig: 'a', muted_at: at(5) }]
    await open('home', s)
    expect(body()).toContain('posted or submitted')
    expect(body()).toContain('Submitting clips to campaigns')
    expect(body()).not.toMatch(/\bhand(ed|ing)? (clips )?in\b|You: /i)
  })
})

describe('new texts on Home', () => {
  const posts = (n: number) => Array.from({ length: n }, (_, i) => ({ id: i + 1, account: 'zz_alpha', submission: 'submitted', views: 1000, need: 500, est_payable_usd: 2, posted_at: at(i + 1) }))
  it('OP3 posts with enough views are counted in words, one and many', async () => {
    for (const [n, words] of [[1, '1 post has enough views to be paid'], [3, '3 posts have enough views to be paid']] as const) {
      const s = world()
      s.posts = posts(n)
      await open('home', s)
      expect(body()).toContain(words)
      cleanup()
    }
  })
  it('OP3 no estimate is explained as missing views or pay rules', async () => {
    const s = world()
    s.posts = [{ id: 1, account: 'zz_alpha', submission: 'submitted', posted_at: at(1) }]
    await open('home', s)
    expect(body()).toContain('Views or pay rules are missing')
  })
  it('OP11 a stop the bot could not fix asks for a repair, and no "You: " stands before an action', async () => {
    const s = world()
    s.muted = [{ lane: 'post', status: 'needs_owner', on_purpose: false, sig: 'a', muted_at: at(5), until: 'new bot code is installed, or a few hours have passed', until_at: at(-600) }]
    await open('home', s)
    expect(body()).toContain('The bot could not fix this itself. Ask for a repair.')
    expect(body()).not.toContain('unless you stopped it')
    expect(body()).not.toContain('You: ')
    expect(body()).toMatch(/Starts again after the next update, or in a few hours, or .+ at the latest\./)
  })
})

describe('OS10 whose pictures are asked for', () => {
  const FOREIGN = 'https://pics.example.org/a.jpg'
  const sources = () => [...document.querySelectorAll('img')].map(i => i.getAttribute('src'))
  it.each(['home', 'clips'] as const)('OS10 %s asks no other host for a picture the bot sends', async name => {
    const s = withPost('https://www.instagram.com/reel/madeupREEL1/', 'instagram')
    s.posts![0].thumb_url = FOREIGN
    s.stored_clips = [{ clip_id: 'k', title: 'Stored one', account: 'zz_alpha', state: 'ready', thumb_url: 'https://evil.example/b.jpg' }]
    await open(name, s)
    expect(sources()).toEqual([])
  })
  it('OS10 OS6 Research shows its own picture from any host, and the sign when it fails', async () => {
    const s = world()
    s.research!.references = [{ url: 'https://youtu.be/refrefref01', title: 'Pictured reference', status: 'new', thumbnail: FOREIGN, metrics: { perf: 3 } }]
    answers.researchList = { ok: true, last_run: null, cooldowns: [], suggestions: [suggestion({ id: 'f1', kind: 'source', title: 'Pictured footage', url: 'https://www.youtube.com/watch?v=footfoot001', thumbnail: 'https://cdn.example.net/f.jpg' })] }
    answers.connections = { ok: true, connections: [{ marketplace: 'vyro', status: 'connected' }] }
    await open('research', s)
    expect(sources()).toEqual(expect.arrayContaining([FOREIGN, 'https://cdn.example.net/f.jpg']))
    for (const src of [FOREIGN, 'https://cdn.example.net/f.jpg']) {
      const i = document.querySelector<HTMLImageElement>(`img[src="${src}"]`)!
      const h = i.parentElement!
      fireEvent.error(i)
      expect(img(h)).toBeNull()
      expect(sign(h)).not.toBeNull()
    }
  })
})
