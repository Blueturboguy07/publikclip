// @vitest-environment jsdom
// The four screens, used the way a person uses them. Labels were read off the rendered screen;
// every expected value is worked out from the rules by hand.
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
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
import { answers, bot, changes, failed, ok, resetFakes } from './fakes'
import { go, show } from './harness'
import { world } from './world'
import { card, cardNames, cards, detailsButton, openDetails } from './cards'

beforeEach(() => { resetFakes(); localStorage.clear(); go.mockReset() })
afterEach(() => { cleanup(); vi.useRealTimers() })

const reads = (s: RawStatus = world()) => bot.read.mockResolvedValue(ok(s))
const loaded = async (name: 'home' | 'clips' | 'campaigns' | 'research', s?: RawStatus) => {
  reads(s)
  const r = show(name)
  await screen.findByText(/Bot reported/)
  return r
}
const settled = () => act(async () => { await new Promise(r => setTimeout(r, 200)) })
const fig = (name: string) => within(screen.getByLabelText('Money')).getByText(name).parentElement!.textContent!.slice(name.length)
const lane = (account: string) => screen.getAllByText(account)[0].closest('[data-account-id], li')! as HTMLElement
const tiles = (account: string) => within(lane(account)).queryAllByRole('button')
const rows = (c: HTMLElement) => [...c.querySelectorAll<HTMLElement>('ul.dk-rows > li')]
const titles = (c: HTMLElement) => rows(c).map(r => r.querySelector('strong')!.textContent)
const group = (name: string) => within(screen.getByRole('group', { name }))
const chip = (g: string, start: string) => group(g).getByRole('button', { name: new RegExp(`^${start}`) })
const chipN = (b: HTMLElement) => Number(b.querySelector('span')!.textContent!.replace(/\D/g, ''))
const dialog = () => document.querySelector<HTMLDialogElement>('dialog[open]')
const barWidth = (el: HTMLElement) => parseFloat(el.querySelector('.dk-meter rect:not(.dk-meter-all)')!.getAttribute('width')!)

describe('Home: the money', () => {
  it('OP1 OP2 OP3 each figure is its own, unknown is a word, the estimate is marked', async () => {
    await loaded('home')
    expect(fig('Paid out')).toBe('$0.00')
    expect(fig('Approved')).toBe('$41.25')
    expect(fig('Pending')).toBe('Unknown')
    // post 1 reaches 500 with 1.00; post 3 is below 9,000 so 0; post 4 has no views so it is left out
    expect(fig('Our estimate')).toMatch(/^~\$1\.00/)
    expect(fig('Our estimate')).toMatch(/1 unknown/)
    expect(document.body.textContent).not.toMatch(/98,?765/)
  })
  it('OP3 without the full list the estimate is Unknown, not the bot estimate', async () => {
    const s = world()
    delete s.posts
    await loaded('home', s)
    expect(fig('Our estimate')).not.toMatch(/\d|\$/)
    expect(document.body.textContent).not.toMatch(/98,?765|~\$/)
  })
  it('OP2 OP3 an unknown estimate is shown as the word Unknown', async () => {
    const s = world()
    delete s.posts
    await loaded('home', s)
    expect(fig('Our estimate')).toMatch(/^Unknown/)
  })
  it('OP2 a status that says nothing puts no number of money on the screen', async () => {
    reads({})
    show('home')
    await screen.findByLabelText('Money')
    for (const n of ['Paid out', 'Approved', 'Pending']) expect(fig(n)).toMatch(/^Unknown/)
    expect(fig('Our estimate')).not.toMatch(/\d/)
    expect(document.body.textContent).not.toContain('$')
  })
  it('OP4 unread views are drawn as Not read, never as 0', async () => {
    await loaded('home')
    const newest = tiles('zz_alpha').at(-1)!
    expect(newest.textContent).toContain('Not read')
    expect(newest.textContent).not.toMatch(/(^|\D)0 views/)
  })
  it('OP14 bars share one scale and an unread post has none', async () => {
    await loaded('home')
    // the most viewed post drawn is Beta with 5,000
    const [second, third, newest] = tiles('zz_alpha')
    expect(barWidth(second)).toBeCloseTo(40, 5)
    // the third is pending at 100 of 9,000 needed views: no bar (OP20)
    expect(third.querySelector('.dk-meter')).toBeNull()
    expect(barWidth(tiles('zz_beta')[0])).toBeCloseTo(100, 5)
    expect(newest.querySelector('.dk-meter')).toBeNull()
  })
})

describe('Home: accounts, next posts, what needs the owner', () => {
  it('OS4 for any posts of an account: the three newest, oldest of them first', async () => {
    const ages = fc.uniqueArray(fc.integer({ min: 1, max: 50_000 }), { maxLength: 7 })
    await fc.assert(fc.asyncProperty(ages, async list => {
      const posts = list.map((age, i) => ({ id: i + 1, account: 'zz_alpha', platform: 'youtube', views: age, posted_at: new Date(Date.now() - age * 60_000).toISOString(), submission: 'submitted' }))
      reads({ ...world(), posts, recent_posts: posts, post_plan: [{ account: 'zz_alpha' }], posts_today: {}, stored_clips: [] })
      show('home')
      await screen.findByText(/Bot reported/)
      const got = tiles('zz_alpha').map(t => Number(t.getAttribute('aria-label')!.split(', ')[1].replace(/\D/g, '')))
      cleanup()
      expect(got).toEqual([...list].sort((a, b) => a - b).slice(0, 3).reverse())
    }), { seed: 20261224, numRuns: 25 })
  }, 60_000)
  it('OS4 the three newest posts, the newest beside the next slot', async () => {
    await loaded('home')
    expect(tiles('zz_alpha').map(t => t.getAttribute('aria-label')!.split(', ')[1])).toEqual(['2,000 views', '100 of 9,000 views needed', 'No views read yet'])
  })
  const todayOf = (account: string) => {
    const label = [...lane(account).querySelectorAll('.acc-m-label')].find(el => el.textContent?.trim() === 'Today')
    return label?.parentElement?.querySelector('.acc-val')?.textContent?.trim() ?? lane(account).textContent!
  }
  it('OP8 posts today: the number, 0 for an account not listed, nothing made up without the table', async () => {
    await loaded('home')
    expect(todayOf('zz_alpha')).toBe('1')
    expect(todayOf('zz_beta')).toBe('0')
    cleanup()
    const s = world()
    delete s.posts_today
    await loaded('home', s)
    expect(todayOf('zz_alpha')).toBe('Unknown')
    expect(todayOf('zz_beta')).toBe('Unknown')
    expect(document.body.textContent).not.toMatch(/\d today/)
  })
  it('OP9 an account with no posts is still shown', async () => {
    await loaded('home')
    expect(lane('zz_gamma')).toBeTruthy()
    expect(lane('zz_gamma').querySelectorAll('.dk-tile')).toHaveLength(0)
  })
  it('OP10 the next slot: clip, the bot reason as written, Due now', async () => {
    await loaded('home')
    expect(lane('zz_alpha').textContent).toContain('Clip waiting to go')
    expect(lane('zz_beta').textContent).toContain('zq odd reason from the bot')
    expect(lane('zz_gamma').textContent).toContain('Due now')
  })
  it('OP10 when the bot says nothing about next posts, the column goes and one line says so', async () => {
    const s = world()
    s.post_plan = [{ account: 'zz_alpha' }, { account: 'zz_beta' }]
    await loaded('home', s)
    expect(screen.queryByText('Next post')).toBeNull()
    expect(document.body.textContent).toMatch(/next post[^.]*(unknown|not known)/i)
  })
  it('OP11 nothing to do is said only when the lists are there', async () => {
    await loaded('home')
    expect(screen.getByText('Nothing right now')).toBeTruthy()
    cleanup()
    const s = world()
    delete s.blocks
    await loaded('home', s)
    expect(screen.queryByText('Nothing right now')).toBeNull()
    expect(screen.getByRole('heading', { name: 'Needs you' }).parentElement!.textContent).toContain('Unknown')
  })
  it('OP11 OS7 a stop made on purpose is one line of its own and the list still says nothing', async () => {
    const s = world()
    s.muted = [{ lane: 'post', status: 'needs_owner', on_purpose: true, error: 'Traceback RAWERR-42', sig: 'zz', muted_at: s.time }]
    await loaded('home', s)
    expect(screen.getByText('Nothing right now')).toBeTruthy()
    const line = screen.getByText('Posting: stopped on purpose')
    expect(line.closest('ul')).toBeNull()
    expect(screen.queryAllByText(/stopped on purpose/)).toHaveLength(1)
    expect(document.body.textContent).not.toContain('RAWERR')
  })
  it('OP11 the raw error of a stop sits closed behind Technical details', async () => {
    const s = world()
    s.muted = [{ lane: 'post', status: 'needs_owner', on_purpose: false, error: 'Traceback RAWERR-42', sig: 'zz', muted_at: s.time }]
    await loaded('home', s)
    const raw = screen.getByText(/RAWERR-42/)
    expect(raw.closest('details')).not.toBeNull()
    expect(raw.closest('details')!.open).toBe(false)
    expect(raw.closest('details')!.querySelector('summary')!.textContent).toContain('Technical details')
  })
  it('OP7 OP11 a snapshot from three days ago is named as something that needs the owner', async () => {
    const s = world()
    s.time = new Date(Date.now() - 3 * 86_400_000).toISOString()
    await loaded('home', s)
    expect(screen.queryByText('Nothing right now')).toBeNull()
  })
})

describe('OS5 opening a post', () => {
  const rejected = () => screen.getByRole('button', { name: /2,000 views, Rejected/ })
  const opened = async () => {
    await loaded('home')
    const user = userEvent.setup()
    await user.click(rejected())
    expect(dialog()).not.toBeNull()
    return user
  }
  const closedWithFocusBack = () => {
    expect(dialog()).toBeNull()
    expect(document.activeElement).toBe(rejected())
  }
  it('OS5 shows the reason of a rejected post', async () => {
    await opened()
    expect(within(dialog()!).getByText('Made-up reason: too short')).toBeTruthy()
  })
  it('OS5 closes with Close and gives focus back', async () => {
    const user = await opened()
    await user.click(within(dialog()!).getByRole('button', { name: 'Close' }))
    await waitFor(closedWithFocusBack)
  })
  it('OS5 closes with Escape and gives focus back', async () => {
    const user = await opened()
    await user.keyboard('{Escape}')
    await waitFor(closedWithFocusBack)
  })
  it('OS5 closes on a click outside and gives focus back', async () => {
    const user = await opened()
    // a click on the dimmed page around a modal dialog lands on the dialog element itself
    await user.click(dialog()!)
    await waitFor(closedWithFocusBack)
  })
  it('OS5 a click inside does not close', async () => {
    const user = await opened()
    await user.click(within(dialog()!).getByText('Made-up reason: too short'))
    expect(dialog()).not.toBeNull()
  })
  it('OS5 opens from the keyboard', async () => {
    await loaded('home')
    const user = userEvent.setup()
    rejected().focus()
    await user.keyboard('{Enter}')
    expect(dialog()).not.toBeNull()
  })
  it('OS5 rejected without a reason says Reason unknown, other posts do not', async () => {
    await loaded('home')
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: /5,000 views, Rejected/ }))
    expect(dialog()!.textContent).toContain('Reason unknown')
    await user.click(within(dialog()!).getByRole('button', { name: 'Close' }))
    await user.click(screen.getByRole('button', { name: /100 of 9,000 views needed, Pending/ }))
    expect(dialog()!.textContent).not.toContain('Reason unknown')
  })
})

describe('OS6 pictures', () => {
  it('OS6 a picture that cannot be loaded is replaced by a sign', async () => {
    const { container } = await loaded('home')
    const img = container.querySelector('img')!
    const holder = img.parentElement!
    // every picture address there is for this post fails, one after the other
    fireEvent.error(img)
    for (let i = 0; i < 3 && holder.querySelector('img'); i++) fireEvent.error(holder.querySelector('img')!)
    expect(holder.querySelector('img')).toBeNull()
    expect(holder.querySelector('svg')).not.toBeNull()
  })
})

describe('OS2 the states of a read', () => {
  it('OS2 while the first read runs there are no figures', async () => {
    bot.read.mockReturnValue(new Promise(() => {}))
    show('home')
    expect(document.querySelector('main')!.textContent).not.toMatch(/\$|\d|Unknown|Nothing right now/)
  })
  it('OS2 first read failed: the reason, Try again that reads again, Go to Studio', async () => {
    bot.read.mockResolvedValueOnce(failed('Made-up: signed out of gh'))
    show('home')
    await screen.findByText('Made-up: signed out of gh')
    expect(document.body.textContent).not.toContain('$')
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Go to Studio' }))
    expect(go.mock.calls.at(-1)![0]).toBe('studio')
    reads()
    await user.click(screen.getByRole('button', { name: 'Try again' }))
    await screen.findByLabelText('Money')
    expect(fig('Approved')).toBe('$41.25')
  })
  it('OS2 a later failed read keeps the numbers and shows why', async () => {
    await loaded('home')
    bot.read.mockResolvedValue(failed('Made-up: network gone'))
    await userEvent.setup().click(screen.getByRole('button', { name: 'Read again' }))
    await screen.findByText(/Made-up: network gone/)
    expect(fig('Approved')).toBe('$41.25')
  })
  it('OS2 reload shows the new numbers', async () => {
    await loaded('home')
    reads({ ...world(), money: { approved_net_usd: 77 } })
    await userEvent.setup().click(screen.getByRole('button', { name: 'Read again' }))
    await waitFor(() => expect(fig('Approved')).toBe('$77.00'))
  })
})

describe('OS3 reading again', () => {
  const tick = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })
  const visible = (v: 'visible' | 'hidden') => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => v })
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => v === 'hidden' })
    document.dispatchEvent(new Event('visibilitychange'))
  }
  afterEach(() => visible('visible'))

  it('OS3 reads every 3 minutes while visible', async () => {
    vi.useFakeTimers()
    reads()
    show('home')
    await tick(0)
    expect(bot.read).toHaveBeenCalledTimes(1)
    await tick(179_000)
    expect(bot.read).toHaveBeenCalledTimes(1)
    await tick(2_000)
    expect(bot.read).toHaveBeenCalledTimes(2)
    await tick(180_000)
    expect(bot.read).toHaveBeenCalledTimes(3)
  })
  it('OS3 does not read while hidden', async () => {
    vi.useFakeTimers()
    reads()
    show('home')
    await tick(0)
    await act(async () => visible('hidden'))
    await tick(30 * 60_000)
    expect(bot.read).toHaveBeenCalledTimes(1)
  })
  it('OS3 two reads never overlap', async () => {
    vi.useFakeTimers()
    bot.read.mockResolvedValueOnce(ok(world())).mockReturnValue(new Promise(() => {}))
    show('home')
    await tick(0)
    await tick(20 * 60_000)
    fireEvent.click(screen.getByRole('button', { name: 'Read again' }))
    await tick(0)
    expect(bot.read).toHaveBeenCalledTimes(2)
  })
  it('OS3 ages are redrawn without a new read', async () => {
    vi.useFakeTimers()
    bot.read.mockResolvedValueOnce(ok(world())).mockReturnValue(new Promise(() => {}))
    show('home')
    await tick(0)
    expect(screen.getByRole('status').textContent).toContain('2 min ago')
    await tick(5 * 60_000 + 1000)
    expect(screen.getByRole('status').textContent).toContain('7 min ago')
  })
})

describe('Clips', () => {
  // newest first: the held clip was made 10 min ago, then posts 100, 500, 2000, 3000, 4000 min old
  it('CL2 one card per clip, held clips included', async () => {
    await loaded('clips')
    expect(cardNames()).toEqual(['Held clip', 'Newest clip', 'Beta clip', 'Third clip', 'Second clip', 'Oldest clip'])
  })
  it('CL9 each filter shows as many rows as it counts, and here all rows are in one of the five', async () => {
    await loaded('clips')
    const user = userEvent.setup()
    const all = chipN(chip('State', 'All'))
    const others = group('State').getAllByRole('button').filter(b => !b.textContent!.startsWith('All'))
    expect(others.reduce((a, b) => a + chipN(b), 0)).toBe(all)
    for (const b of others) {
      await user.click(b)
      expect(cards()).toHaveLength(chipN(b))
    }
    await user.click(chip('State', 'All'))
    expect(cards()).toHaveLength(all)
  })
  it('CL6 most viewed first, clips without a number last', async () => {
    await loaded('clips')
    await userEvent.setup().selectOptions(screen.getByLabelText('Order'), 'views')
    const got = cardNames()
    expect(got.slice(0, 4)).toEqual(['Beta clip', 'Second clip', 'Oldest clip', 'Third clip'])
    expect(got.slice(4).sort()).toEqual(['Held clip', 'Newest clip'])
  })
  it('CL2 OP9 the account filter shows only that account, an account with no posts shows none', async () => {
    await loaded('clips')
    const user = userEvent.setup()
    await user.click(chip('Account', 'zz_beta'))
    expect(cardNames()).toEqual(['Held clip', 'Beta clip'])
    await user.click(chip('Account', 'zz_gamma'))
    expect(cards()).toHaveLength(0)
    await user.click(chip('Account', 'All accounts'))
    expect(cards()).toHaveLength(6)
  })
  it('CL5 account views are not added up from the rows', async () => {
    await loaded('clips')
    expect(screen.getByRole('group', { name: 'Account' }).textContent).not.toMatch(/3,?100|8,?100/)
  })
  it('CL5 the bot total is shown when sent: on Home, while the account tabs carry no figure', async () => {
    const sent = { ...world(), accounts: [{ account: 'zz_alpha', views: 654321 }] }
    await loaded('clips', sent)
    expect(screen.getByRole('group', { name: 'Account' }).textContent).not.toMatch(/\d/)
    cleanup()
    await loaded('home', sent)
    expect(lane('zz_alpha').textContent).toContain('654,321')
  })
  it('OP4 unread views are left out, never shown as 0, on the card and in its details', async () => {
    await loaded('clips')
    expect(card('Newest clip').textContent).not.toMatch(/(^|\D)0 views/)
    expect(card('Newest clip').textContent).toContain('Pending')
    const d = await openDetails(userEvent.setup(), 'Newest clip')
    expect([...d.querySelectorAll('dt')].map(t => t.textContent)).not.toContain('Views')
    expect(d.textContent).not.toMatch(/(^|\D)0 views/)
  })
  it('OP6 a post below the smallest payout still says how many views it needs', async () => {
    await loaded('clips')
    const d = await openDetails(userEvent.setup(), 'Third clip')
    expect(card('Third clip').textContent! + d.textContent!).toContain('9,000')
  })
  it('OS5 a clip opens and closes with the keyboard, focus back on its View details', async () => {
    await loaded('clips')
    const user = userEvent.setup()
    detailsButton('Second clip').focus()
    await user.keyboard('{Enter}')
    expect(dialog()!.textContent).toContain('Second clip')
    expect(dialog()!.textContent).toContain('Rejected')
    await user.keyboard('{Escape}')
    await waitFor(() => expect(dialog()).toBeNull())
    expect(document.activeElement).toBe(detailsButton('Second clip'))
  })
  it('OS5 CL15 the details of a rejected clip say why it was rejected', async () => {
    await loaded('clips')
    const d = await openDetails(userEvent.setup(), 'Second clip')
    expect(d.textContent).toContain('Made-up reason: too short')
  })
  it('CL3 UX500 UX501 omits unsigned zero marketplace, shows Not read yet when unread with stored zeros, and real amounts once read', async () => {
    const bucket = (m: string, last: string | null, total = 1) => ({ marketplace: m, total, approved: 0, paid: 0, pending: total, rejected: 0, accrued_gross_usd: 0, accrued_net_usd: 0, paid_usd: 0, wallet_balance_usd: 0, last_synced_at: last })
    const user = userEvent.setup()
    // UX500: marketplace with neither sign-in nor money is omitted (empty panel with Connect platforms, never $0).
    answers.marketplaceEarnings = { ok: true, total: 0, approved: 0, paid: 0, pending: 0, rejected: 0, accrued_gross_usd: 0, accrued_net_usd: 0, paid_usd: 0, by_marketplace: { vyro: bucket('vyro', null, 0) }, submissions: [] }
    await loaded('clips')
    await user.click(screen.getByRole('button', { name: 'Payouts' }))
    expect(screen.queryByTestId('payout-row-vyro')).toBeNull()
    expect(screen.getByRole('button', { name: /connect platforms/i })).toBeTruthy()
    expect(document.body.textContent).not.toMatch(/\$0(?:\.00)?\b/)
    cleanup()
    // CL3 + UX501: visible marketplace whose numbers were never read (last_synced_at: null, stored 0s) shows "Not read yet" on all three amounts, never "$0" or "$0.00".
    answers.marketplaceEarnings = { ok: true, total: 1, approved: 0, paid: 0, pending: 1, rejected: 0, accrued_gross_usd: 0, accrued_net_usd: 0, paid_usd: 0, by_marketplace: { vyro: bucket('vyro', null, 1) }, submissions: [] }
    await loaded('clips')
    await user.click(screen.getByRole('button', { name: 'Payouts' }))
    const vyroUnread = screen.getByTestId('payout-row-vyro')
    expect([...vyroUnread.querySelectorAll('dd > span:first-child')].map((el) => el.textContent)).toEqual([
      'Not read yet',
      'Not read yet',
      'Not read yet',
    ])
    expect(vyroUnread.textContent).not.toMatch(/\$0(?:\.00)?\b/)
    cleanup()
    // Once last_synced_at is set, confirmed $0.00 amounts are rendered instead of "Not read yet".
    answers.marketplaceEarnings = { ok: true, total: 1, approved: 0, paid: 0, pending: 1, rejected: 0, accrued_gross_usd: 0, accrued_net_usd: 0, paid_usd: 0, by_marketplace: { vyro: bucket('vyro', new Date().toISOString(), 1) }, submissions: [] }
    await loaded('clips')
    await user.click(screen.getByRole('button', { name: 'Payouts' }))
    await waitFor(() => {
      const vyroRead = screen.getByTestId('payout-row-vyro')
      expect([...vyroRead.querySelectorAll('dd > span:first-child')].map((el) => el.textContent)).toEqual([
        '$0.00',
        '$0.00',
        '$0.00',
      ])
    })
  })
  // The four states are written for Home only, so Clips is held to: no row and no number is made up.
  it('OS1 signed out: no clip and no money is made up', async () => {
    bot.read.mockResolvedValue(failed('Made-up: signed out of gh'))
    show('clips')
    await settled()
    expect(cards()).toHaveLength(0)
    expect(document.body.textContent).not.toContain('$')
  })
})

describe('Campaigns', () => {
  it('CA8 worked on, then skipped, then not joined, then closed', async () => {
    const { container } = await loaded('campaigns')
    expect(titles(container)).toEqual(['Made Up Show', 'Paused Thing', 'Zero Pays', 'Old Thing'])
  })
  it('CA2 CA3 overspent is $0 left, unread is Unknown, a campaign worth $0 says $0', async () => {
    const { container } = await loaded('campaigns')
    const cells = (i: number) => [...rows(container)[i].querySelectorAll('.dk-row-num')].map(c => c.textContent!.replace(/\s+/g, ' ').trim())
    expect(cells(0).slice(0, 3)).toEqual(['$2.00 YouTube', '500', '$0.00'])
    expect(cells(2).slice(0, 3)).toEqual(['$0.00 YouTube', 'Unknown', 'Unknown'])
  })
  it('CA4 standing filters, marketplace and search show only their rows', async () => {
    const { container } = await loaded('campaigns')
    const user = userEvent.setup()
    const want: Record<string, string[]> = { 'Worked on': ['Made Up Show'], Joined: [], Skipped: ['Paused Thing'], 'Not joined': ['Zero Pays'], Closed: ['Old Thing'] }
    for (const [name, list] of Object.entries(want)) {
      await user.click(chip('Standing', name))
      expect(titles(container)).toEqual(list)
      expect(chipN(chip('Standing', name))).toBe(list.length)
    }
    await user.click(chip('Standing', 'All'))
    await user.selectOptions(screen.getByLabelText('Marketplace'), 'clipster')
    expect(titles(container)).toEqual(['Zero Pays'])
    await user.selectOptions(screen.getByLabelText('Marketplace'), '')
    await user.type(screen.getByLabelText('Search campaigns'), 'paused')
    expect(titles(container)).toEqual(['Paused Thing'])
    await user.clear(screen.getByLabelText('Search campaigns'))
    expect(titles(container)).toHaveLength(4)
  })
  it('CA5 CA13 a blocked campaign with an unknown code says "Reason unknown"; the code is under Technical details', async () => {
    const s = world()
    s.campaigns![2].blocked = 'zz_new_block_code'
    const { container } = await loaded('campaigns', s)
    // UX53: campaign rows also render Skip/Work on buttons; click the row's main open button
    const zeroRow = rows(container).find(r => r.textContent!.includes('Zero Pays'))!
    await userEvent.setup().click(zeroRow.querySelector<HTMLButtonElement>('button.dk-row-main') ?? within(zeroRow).getAllByRole('button')[0])
    expect(dialog()!.textContent).toContain('Reason unknown')
    const code = within(dialog()!).getByText('zz_new_block_code').closest('details')!
    expect([code.open, code.querySelector('summary')!.textContent]).toEqual([false, 'Technical details'])
    expect(rows(container).find(r => r.textContent!.includes('Zero Pays'))!.textContent).not.toContain('zz_new')
  })
  it('CA1 two campaigns with one title stay two rows', async () => {
    const s = world()
    s.campaigns = [{ title: 'Twin', source: 'vyro', cpm: { youtube: 1 } }, { title: 'Twin', source: 'vyro', cpm: { youtube: 2 } }]
    const { container } = await loaded('campaigns', s)
    expect(titles(container)).toEqual(['Twin', 'Twin'])
  })
  it('OS5 a campaign opens and closes, focus back on it', async () => {
    const { container } = await loaded('campaigns')
    const user = userEvent.setup()
    // UX53: campaign rows also render Skip/Work on buttons; target the row's main open button
    const button = () => rows(container)[0].querySelector<HTMLButtonElement>('button.dk-row-main') ?? within(rows(container)[0]).getAllByRole('button')[0]
    await user.click(button())
    expect(dialog()!.textContent).toContain('$100.00')
    await user.keyboard('{Escape}')
    await waitFor(() => expect(dialog()).toBeNull())
    expect(document.activeElement).toBe(button())
  })
})

describe('Research', () => {
  const taught = () => screen.getByRole('heading', { name: 'What our results taught' }).closest('section')!
  const refs = () => screen.getByRole('heading', { name: 'Videos to learn from' }).closest('section')!
  it('RE1 RE2 average views, never dollars or percentages, too few stands last with its count', async () => {
    await loaded('research')
    const items = [...within(taught()).getByRole('heading', { name: 'Caption style' }).parentElement!.querySelectorAll('li')].map(l => l.textContent!)
    expect(items).toHaveLength(3)
    expect(items[0]).toMatch(/bold.*4,000.*8 posts/i)
    expect(items[1]).toMatch(/plain.*1,000.*6 posts/i)
    expect(items[2]).toMatch(/tiny.*9,000.*2 posts, too few/i)
    expect(taught().textContent).not.toMatch(/\$|%|777/)
  })
  it('RE3 typical views is the middle of the known counts', async () => {
    await loaded('research')
    // known: 1000, 2000, 100, 5000
    expect(taught().textContent).toMatch(/Made Up Show\s*1,500\s*4 posts/)
  })
  it('RE4 best first, dismissed left out', async () => {
    await loaded('research')
    expect([...refs().querySelectorAll('strong')].map(e => e.textContent)).toEqual(['Strong reference', 'Weak reference'])
  })
  it('RE4 Watch opens that address', async () => {
    await loaded('research')
    await userEvent.setup().click(within(refs()).getAllByRole('button', { name: 'Watch' })[0])
    expect(bot.open).toHaveBeenCalledWith('https://youtu.be/refrefref02')
  })
  it('RE1 without research the screen says Unknown', async () => {
    const s = world()
    delete s.research
    await loaded('research', s)
    expect(taught().textContent).toMatch(/unknown|not sent|does not send/i)
  })
  const notNothing = () => {
    const main = document.querySelector('main')!.textContent!
    expect(main).toContain('Unknown')
    expect(main).not.toMatch(/none found|nothing found|no videos/i)
  }
  it('RE5 never read the bot: Unknown, not that nothing was found', async () => {
    bot.read.mockResolvedValue(failed('Made-up: signed out of gh'))
    show('research')
    await settled()
    notNothing()
  })
  it('RE5 read before, cannot be read now: Unknown, not that nothing was found', async () => {
    await loaded('home')
    cleanup()
    bot.read.mockResolvedValue(failed('Made-up: signed out of gh'))
    show('research')
    await settled()
    notNothing()
  })
})

describe('OS1', () => {
  it('OS1 looking, filtering, opening and reloading change nothing', async () => {
    const user = userEvent.setup()
    for (const name of ['home', 'clips', 'campaigns', 'research'] as const) {
      await loaded(name)
      for (const b of screen.getAllByRole('button')) {
        // these are the controls that are meant to act on this computer
        if (/marketplaces|signed in|Studio|Home|Clips|Campaigns|Research|Score check|Go to/i.test(b.textContent ?? '')) continue
        if (!b.isConnected) continue
        await user.click(b)
        if (dialog()) await user.keyboard('{Escape}')
      }
      cleanup()
    }
    expect(changes()).toEqual([])
  })
})
