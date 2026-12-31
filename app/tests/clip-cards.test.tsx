// @vitest-environment jsdom
// The portrait cards of Clips: what a card says, filter counts, campaign and order choices, the account
// dot and its advice, Escape and focus, and unknown numbers being left out. CL6, CL9, CL13 to CL16, OS8.
import { cleanup, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { atMinutesAgo, dialog, goTab, installUxBBridge, makeBaseDesk, open, settle, text, withAccounts } from './ux-b-kit'
import type { RawPost, RawStored } from '../src/desk/types'
import { card, cardName, cardNames, cards, detailsButton, openDetails, openMenu } from './cards'

afterEach(cleanup)

const DAY = 24 * 60
const ACCOUNTS = [
  { id: 'acc1', platform: 'youtube', handle: 'Healthy Channel', state: 'connected', posting: true },
  { id: 'acc2', platform: 'instagram', handle: 'zz_shadowed', state: 'connected', posting: true },
  { id: 'acc3', platform: 'youtube', handle: 'Quiet Channel', state: 'connected', posting: true }
]

const post = (id: number, title: string, extra: Partial<RawPost>): RawPost => ({
  id,
  clip_id: `clip_${id}`,
  title,
  account: 'acc1',
  platform: 'youtube',
  url: `https://youtube.com/shorts/made${id}`,
  posted_at: atMinutesAgo(id * DAY),
  ...extra
})
const stored = (id: string, title: string, state: string, extra: Partial<RawStored> = {}): RawStored => ({
  clip_id: id,
  title,
  account: 'acc1',
  platform: 'youtube',
  state,
  made_at: atMinutesAgo(30),
  ...extra
})

const POSTS: RawPost[] = [
  post(1, 'Pending Alpha', { submission: 'submitted', campaign: 'Alpha', views: 100, duration_s: 63 }),
  post(2, 'Paid Beta', { submission: 'paid', campaign: 'Beta', views: 9000, account: 'acc2', platform: 'instagram' }),
  post(3, 'Approved Alpha', { submission: 'approved', campaign: 'Alpha', views: 500 }),
  post(4, 'Rejected Beta', { submission: 'rejected', campaign: 'Beta', views: 20000, account: 'acc3' }),
  post(5, 'Pending Unread', { submission: 'submitted', campaign: 'Alpha', views: null, account: 'acc2', platform: 'instagram' })
]
const STORED: RawStored[] = [
  stored('s1', 'Ready Alpha', 'ready', { campaign: 'Alpha' }),
  stored('s2', 'Held Beta', 'held', { campaign: 'Beta', why: 'Held by hand.' }),
  stored('s3', 'Blocked Alpha', 'blocked', { campaign: 'Alpha' }),
  stored('s4', 'Waiting Beta', 'held', { campaign: 'Beta', why_code: 'waits_for_slot', account: 'acc3' })
]

async function openClips(opts: { posts?: RawPost[]; stored?: RawStored[] } = {}) {
  const posts = opts.posts ?? POSTS
  const clips = opts.stored ?? STORED
  const opened: string[] = []
  const run = await open({}, fake => {
    withAccounts(ACCOUNTS)(fake)
    fake.state.desk = makeBaseDesk({
      posts,
      recent_posts: posts,
      stored_clips: clips,
      accounts: [
        { account: 'acc1', platform: 'youtube', handle: 'Healthy Channel', reach: { state: 'ok', median: 800, sampled: 8, views: [900, 700], reason: '', suggestions: [] } },
        {
          account: 'acc2', platform: 'instagram', handle: 'zz_shadowed',
          reach: { state: 'likely_shadowbanned', median: 4, sampled: 6, views: [3, 0, 5], reason: 'Views fell far below usual.', suggestions: [] }
        },
        { account: 'acc3', platform: 'youtube', handle: 'Quiet Channel', reach: { state: 'low', median: 40, sampled: 5, views: [40, 41], reason: '', suggestions: [] } }
      ]
    })
    installUxBBridge(fake)
    fake.answers['plugin:opener|open_url'] = (args: { url: string }) => {
      opened.push(args.url)
      return null
    }
  })
  await goTab(run.user, 'Clips')
  await settle(60)
  return { ...run, opened }
}

const group = (name: string) => within(screen.getByRole('group', { name }))
const stateChip = (label: string) => group('State').getByRole('button', { name: new RegExp(`^${label}\\b`) })
const chipCount = (label: string) => Number(text(stateChip(label)).match(/(\d+)\s*$/)![1])
const accountTab = (name: RegExp) => group('Account').getByRole('button', { name })
const named = () => [...cardNames()].sort()

const EVERY: Record<string, string[]> = {
  All: ['Approved Alpha', 'Blocked Alpha', 'Held Beta', 'Paid Beta', 'Pending Alpha', 'Pending Unread', 'Ready Alpha', 'Rejected Beta', 'Waiting Beta'],
  Ready: ['Ready Alpha'],
  Waiting: ['Waiting Beta'],
  Held: ['Held Beta'],
  Pending: ['Pending Alpha', 'Pending Unread'],
  Approved: ['Approved Alpha'],
  Paid: ['Paid Beta'],
  Problems: ['Blocked Alpha', 'Rejected Beta']
}

async function everyChip(user: Awaited<ReturnType<typeof openClips>>['user'], keep: (name: string) => boolean) {
  for (const [label, all] of Object.entries(EVERY)) {
    const expected = all.filter(keep).sort()
    expect(chipCount(label), `count of ${label}`).toBe(expected.length)
    await user.click(stateChip(label))
    await settle(20)
    expect(named(), `cards under ${label}`).toEqual(expected)
    if (expected.length === 0) expect(screen.getByText('No clip matches this filter')).toBeTruthy()
  }
  await user.click(stateChip('All'))
  await settle(20)
}

describe('filter bar', () => {
  it('CL9 each count is the number of cards that state shows, also inside a campaign and an account', async () => {
    const { user } = await openClips()
    await everyChip(user, () => true)

    await user.selectOptions(screen.getByRole('combobox', { name: 'Campaign' }), 'Beta')
    await settle(20)
    await everyChip(user, n => n.endsWith('Beta'))

    await user.click(accountTab(/Quiet Channel/))
    await settle(20)
    await everyChip(user, n => ['Rejected Beta', 'Waiting Beta'].includes(n))
  })

  it('the campaign choice lists each campaign once and All campaigns brings every card back', async () => {
    const { user } = await openClips()
    const choice = screen.getByRole<HTMLSelectElement>('combobox', { name: 'Campaign' })
    expect([...choice.options].map(o => o.text)).toEqual(['All campaigns', 'Alpha', 'Beta'])
    await user.selectOptions(choice, 'Alpha')
    await settle(20)
    expect(named()).toEqual(EVERY.All.filter(n => n.endsWith('Alpha') || n === 'Pending Unread').sort())
    await user.selectOptions(choice, 'All campaigns')
    await settle(20)
    expect(named()).toEqual(EVERY.All)
  })

  it('CL6 the order choice sorts newest first or most viewed first, with unread views last', async () => {
    const { user } = await openClips({ posts: POSTS, stored: [] })
    expect(cardNames()).toEqual(['Pending Alpha', 'Paid Beta', 'Approved Alpha', 'Rejected Beta', 'Pending Unread'])
    await user.selectOptions(screen.getByRole('combobox', { name: 'Order' }), 'Most viewed first')
    await settle(20)
    expect(cardNames()).toEqual(['Rejected Beta', 'Paid Beta', 'Approved Alpha', 'Pending Alpha', 'Pending Unread'])
    await user.selectOptions(screen.getByRole('combobox', { name: 'Order' }), 'Newest first')
    await settle(20)
    expect(cardNames()[0]).toBe('Pending Alpha')
  })
})

describe('account tabs', () => {
  it('CL16 only the likely shadowbanned account has the dot, and choosing it shows the advice', async () => {
    const { user } = await openClips()
    const tabs = group('Account')
    const dots = tabs.getAllByRole('img', { name: 'Likely shadowbanned' })
    expect(dots).toHaveLength(1)
    expect(dots[0].closest('button')).toBe(accountTab(/zz_shadowed/))
    const advice = 'Try changing the niche of your next clips.'
    expect(text()).not.toContain(advice)

    await user.click(accountTab(/zz_shadowed/))
    await settle(20)
    expect(named()).toEqual(['Paid Beta', 'Pending Unread'])
    for (const line of [
      'Likely shadowbanned',
      'Last 3 clips: 3, 0, 5 views',
      '4 median views across 6 sampled clips',
      'Inferred from recent views. An account restriction is unverified.',
      'Views fell far below usual.',
      'Send an appeal if the platform shows a restriction.',
      advice,
      'Follow and follow back relevant accounts on Instagram.'
    ]) expect(text()).toContain(line)

    await user.click(accountTab(/Healthy Channel/))
    await settle(20)
    expect(text()).not.toContain(advice)
    expect(text()).not.toContain('unverified')

    await user.click(accountTab(/Quiet Channel/))
    await settle(20)
    expect(text()).not.toContain(advice)
    expect(text()).not.toContain('Likely shadowbanned Last')

    await user.click(group('Account').getByRole('button', { name: 'All accounts' }))
    await settle(20)
    expect(named()).toEqual(EVERY.All)
  })
})

describe('the card', () => {
  it('shows campaign, rate, date, platform, length and one line, and keeps actions out of sight', async () => {
    await openClips({
      posts: [post(1, 'Full Card', { submission: 'submitted', campaign: 'Alpha', views: 1234, duration_s: 63, pay_reason: null })],
      stored: [stored('n1', 'Needs Account', 'held', { campaign: 'Beta', why_code: 'reserved_account' })]
    })
    const c = card('Full Card')
    expect(text(c)).toContain('Alpha')
    expect(text(c)).toContain('YouTube')
    expect(c.querySelector('time')!.getAttribute('dateTime')).toBeTruthy()
    expect(within(c).getByLabelText('Duration 1:03')).toBeTruthy()
    expect(text(c)).toContain('1,234 views')
    expect(within(c).getAllByRole('button').map(b => b.getAttribute('aria-label'))).toEqual([
      'View details for Full Card',
      'More actions for Full Card'
    ])
    expect(within(c).queryByRole('menu')).toBeNull()
    expect(text(card('Needs Account'))).toContain('Choose account')
  })

  it('the three-dot menu opens the post at its address and drops only after a yes', async () => {
    const { user, fake, opened } = await openClips({
      posts: [post(1, 'Menu Clip', { submission: 'submitted', campaign: 'Alpha', views: 5 })],
      stored: [stored('s1', 'Drop Me', 'ready')]
    })
    fake.answers['clip-set'] = () => ({ ok: true, state: 'dropped' })
    const sent = () => fake.of('clip-set').map((c: any) => fake.flags(c.args))

    let menu = await openMenu(user, card('Menu Clip'))
    expect(menu.getAllByRole('menuitem').map(i => text(i))).toEqual(['View details', 'Open post', 'Campaign', 'Drop...'])
    await user.click(menu.getByRole('menuitem', { name: 'Open post' }))
    await settle(20)
    expect(opened).toEqual(['https://youtube.com/shorts/made1'])

    menu = await openMenu(user, card('Drop Me'))
    await user.click(menu.getByRole('menuitem', { name: 'Drop...' }))
    await settle(40)
    const confirm = within(within(dialog()!).getByRole('group', { name: 'Drop clip' }))
    expect(sent()).toEqual([])
    await user.click(confirm.getByRole('button', { name: 'Drop' }))
    await settle(40)
    expect(sent()).toEqual([expect.objectContaining({ id: 's1', action: 'drop' })])
  })

  it('a paid clip offers no Drop', async () => {
    const { user } = await openClips()
    const menu = await openMenu(user, card('Paid Beta'))
    expect(menu.queryByRole('menuitem', { name: 'Drop...' })).toBeNull()
  })
})

describe('Escape and focus', () => {
  it('Escape closes the card menu and returns to its three dots', async () => {
    const { user } = await openClips()
    await openMenu(user, card('Ready Alpha'))
    await user.keyboard('{Escape}')
    await settle(20)
    expect(within(card('Ready Alpha')).queryByRole('menu')).toBeNull()
    expect(document.activeElement).toBe(within(card('Ready Alpha')).getByRole('button', { name: 'More actions for Ready Alpha' }))
    expect(dialog()).toBeNull()
  })

  it('CL14 Escape closes an open menu first, then the details, and focus goes back to the card', async () => {
    const { user } = await openClips()
    const d = await openDetails(user, 'Ready Alpha')
    await openMenu(user, d)
    await user.keyboard('{Escape}')
    await settle(30)
    expect(within(d).queryByRole('menu')).toBeNull()
    expect(dialog()).toBeTruthy()
    await user.keyboard('{Escape}')
    await settle(40)
    expect(dialog()).toBeNull()
    expect(document.activeElement).toBe(detailsButton('Ready Alpha'))
  })

  it('details opened from the card menu give focus back to the card when closed', async () => {
    const { user } = await openClips()
    const menu = await openMenu(user, card('Pending Alpha'))
    await user.click(menu.getByRole('menuitem', { name: 'View details' }))
    await settle(40)
    expect(dialog()).toBeTruthy()
    await user.keyboard('{Escape}')
    await settle(40)
    expect(dialog()).toBeNull()
    expect(card('Pending Alpha').contains(document.activeElement)).toBe(true)
  })
})

describe('unknown numbers', () => {
  const bare: RawPost = { id: 9, clip_id: 'clip_bare', title: 'Bare Clip', account: 'acc1', platform: 'youtube', submission: 'submitted', url: 'https://youtube.com/shorts/bare', views: null }

  it('a card with nothing read shows no number at all', async () => {
    await openClips({ posts: [bare], stored: [] })
    const c = card('Bare Clip')
    expect(text(c)).not.toMatch(/\d/)
    expect(within(c).queryByLabelText(/^Duration/)).toBeNull()
    expect(c.querySelector('time')).toBeNull()
  })

  it('the details of that clip leave every unread number out, never 0 or Unknown', async () => {
    const { user } = await openClips({ posts: [bare], stored: [] })
    const d = await openDetails(user, 'Bare Clip')
    const terms = within(d).queryAllByRole('term').map(t => text(t))
    for (const name of ['Views', 'Likes', 'Comments', 'Engagement', 'Paid', 'Approved for this post', 'Our estimate', 'Pay per 1,000 views']) {
      expect(terms).not.toContain(name)
    }
    expect(text(d)).not.toMatch(/\$\d|\b0\b/)
  })

  it('a number that was read as zero is shown as zero', async () => {
    await openClips({ posts: [{ ...bare, views: 0 }], stored: [] })
    expect(text(card('Bare Clip'))).toContain('0 views')
  })

  // DISPUTE D3: the details of a clip that may or may not be online write "Unknown" for numbers not read.
  it('an unconfirmed clip leaves unread numbers out of its details', async () => {
    const { user } = await openClips({ posts: [{ ...bare, submission: undefined, status: 'unknown', campaign: 'Alpha' }], stored: [] })
    const d = await openDetails(user, 'Bare Clip')
    const values = within(d).queryAllByRole('definition').map(t => text(t))
    expect(values).not.toContain('Unknown')
  })
})

describe('Views over time', () => {
  it('OS8 is closed until opened, and the graph has no clip name or other words written in it', async () => {
    const { user } = await openClips()
    const title = screen.getByText('Views over time')
    const box = title.closest('details')!
    expect(box.open).toBe(false)
    await user.click(title)
    await settle(20)
    expect(box.open).toBe(true)
    const graph = within(box).getByRole('group', { name: 'Views by posting time' })
    expect(within(graph).getAllByRole('button')).toHaveLength(4)
    const written = [...graph.querySelectorAll('text')].map(t => t.textContent ?? '')
    for (const words of written) {
      expect(words).toMatch(/^([\d,]+|(Mon|Tue|Wed|Thu|Fri|Sat|Sun) .*\d|Today.*|Yesterday.*|\d.*)$/)
      for (const name of cards().map(cardName)) expect(words).not.toContain(name)
    }
  })
})
