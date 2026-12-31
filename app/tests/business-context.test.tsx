// @vitest-environment jsdom
// BC1-BC9 web panel tests: offered profiles, nothing read by itself, prices before click,
// true facts & errors shown, optional non-blocking reads, and reactive account updates without restart.
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, screen, waitFor, within } from '@testing-library/react'
import { open, press, settle, tab, text } from './au/kit'
import {
  classifyBusinessInput,
  formatRealViews,
  mergeOfferedProfiles
} from '../src/accounts/businessContext'
import type { BusinessSource } from '../src/types'

afterEach(cleanup)

interface BizCall {
  cmd: string
  args: { args: string[] }
}

function bizCalls(fake: any): string[][] {
  return (fake.other as BizCall[])
    .filter(c => c.cmd === 'business_context_tool')
    .map(c => c.args?.args ?? [])
}

function offeredBox(): HTMLElement | null {
  return document.querySelector<HTMLElement>('.bc-offered')
}

function offeredChips(): HTMLButtonElement[] {
  return [...document.querySelectorAll<HTMLButtonElement>('.bc-offer-chip')]
}

function makeWebsiteSource(overrides: Partial<BusinessSource> = {}): BusinessSource {
  return {
    id: 'website:https://northstar.example',
    kind: 'website',
    input: 'northstar.example',
    url: 'https://northstar.example',
    handle: null,
    channel_id: null,
    name: 'Northstar Bakery',
    summary: 'Small-batch sourdough and morning pastries.',
    headings: ['Fresh Sourdough', 'Morning Croissants'],
    excerpt: 'Baked fresh every morning.',
    discovered: [
      {
        id: 'instagram:northstar_ig',
        kind: 'instagram',
        handle: 'northstar_ig',
        url: 'https://www.instagram.com/northstar_ig/'
      },
      {
        id: 'youtube:northstar_yt',
        kind: 'youtube',
        handle: 'northstar_yt',
        url: 'https://www.youtube.com/@northstar_yt'
      }
    ],
    posts: [],
    posts_count: null,
    best_post: null,
    fetched_at: Math.floor(Date.now() / 1000),
    charge_micros: 0,
    ...overrides
  }
}

function makeSocialSource(overrides: Partial<BusinessSource> = {}): BusinessSource {
  return {
    id: 'instagram:northstar_ig',
    kind: 'instagram',
    input: '@northstar_ig',
    url: 'https://www.instagram.com/northstar_ig/',
    handle: 'northstar_ig',
    channel_id: null,
    name: '@northstar_ig',
    summary: 'Behind the counter at Northstar Bakery.',
    headings: [],
    excerpt: '',
    discovered: [],
    posts: [
      {
        id: 'p1',
        caption: 'Why our country loaf has a blistered crust',
        views: 48200,
        published_at: '2026-12-20T09:00:00Z'
      }
    ],
    posts_count: 12,
    best_post: {
      caption: 'Why our country loaf has a blistered crust',
      views: 48200,
      published_at: '2026-12-20T09:00:00Z'
    },
    fetched_at: Math.floor(Date.now() / 1000),
    charge_micros: 60000,
    ...overrides
  }
}

function wireBizMock(
  fake: any,
  initialSources: BusinessSource[] = [],
  onCommand?: (args: string[], store: BusinessSource[]) => any
) {
  const store: BusinessSource[] = [...initialSources]
  fake.answers.business_context_tool = (payload: { args: string[] }) => {
    const args = payload?.args ?? []
    if (onCommand) {
      const custom = onCommand(args, store)
      if (custom !== undefined) return custom
    }
    const verb = args[0]
    if (verb === 'list') {
      return { ok: true, sources: [...store] }
    }
    if (verb === 'remove') {
      const idIdx = args.indexOf('--id')
      const id = idIdx >= 0 ? args[idIdx + 1] : ''
      const idx = store.findIndex(s => s.id === id)
      const removed = idx >= 0
      if (removed) store.splice(idx, 1)
      return { ok: true, removed, sources: [...store] }
    }
    return { ok: true, sources: [...store] }
  }
  return store
}

describe('BC1 / BC5 One field, nothing read by itself, prices shown before click', () => {
  it('BC1/BC5 Onboarding renders one input ("Your website or @handle") with one button, calls only list on mount (never read), and shows prices before click', async () => {
    const { fake, user } = await open(
      { setup: { has_gemini_key: true, onboarded: false } },
      f => {
        wireBizMock(f, [])
      }
    )

    // BC5: Opening the app calls ONLY 'list', never 'read' or 'refresh'.
    await waitFor(() => {
      expect(bizCalls(fake).length).toBeGreaterThanOrEqual(1)
    })
    expect(bizCalls(fake).every(a => a[0] === 'list')).toBe(true)

    // BC1: One input with placeholder "Your website or @handle" and one Read button.
    const input = screen.getByPlaceholderText('Your website or @handle')
    expect(input).toBeTruthy()
    const readBtn = screen.getByRole('button', { name: /^read$/i })
    expect(readBtn).toBeTruthy()

    // BC1 + BC5: Typing bare @northstar defaults to Instagram and shows price BEFORE click.
    await user.type(input, '@northstar')
    await settle()
    expect(screen.getByRole('radio', { name: /^instagram$/i }).getAttribute('aria-checked')).toBe('true')
    expect(text()).toMatch(/up to \$0\.06/i)
    expect(text()).toMatch(/12/i)
    expect(text()).toMatch(/7 days/i)
    // Still zero read calls before clicking Read.
    expect(bizCalls(fake).filter(a => a[0] === 'read')).toHaveLength(0)

    // BC1 + BC5: One click switches bare @handle to TikTok (paid) or YouTube (free).
    await user.click(screen.getByRole('radio', { name: /^tiktok$/i }))
    await settle()
    expect(screen.getByRole('radio', { name: /^tiktok$/i }).getAttribute('aria-checked')).toBe('true')
    expect(text()).toMatch(/up to \$0\.06/i)

    await user.click(screen.getByRole('radio', { name: /^youtube$/i }))
    await settle()
    expect(screen.getByRole('radio', { name: /^youtube$/i }).getAttribute('aria-checked')).toBe('true')
    expect(text()).toMatch(/free/i)
    expect(bizCalls(fake).filter(a => a[0] === 'read')).toHaveLength(0)
  })

  it('BC5 with non-publik engine (ollama), IG and TikTok show "Reading posts needs Publik API" with zero read calls while website still works', async () => {
    const webSource = makeWebsiteSource()
    const { fake, user } = await open(
      {
        llm: 'ollama',
        setup: { has_gemini_key: true, onboarded: true },
        accounts: [
          { id: 'ig-1', platform: 'instagram', handle: 'bakery_ig', state: 'connected', active: true, posting: false }
        ]
      },
      f => {
        wireBizMock(f, [], (args, store) => {
          if (args[0] === 'read') {
            store.push(webSource)
            return { ok: true, source: webSource, sources: [...store], charge_micros: 0 }
          }
          return undefined
        })
      }
    )

    await user.click(tab('Home')!)
    await settle()

    // Clicking an offered Instagram chip under ollama shows exact BC5 message and makes ZERO backend read calls.
    const igChip = await screen.findByRole('button', { name: /instagram.*@bakery_ig/i })
    expect(igChip.textContent).toMatch(/needs publik api/i)
    await user.click(igChip)
    await settle()

    const alert = screen.getByRole('alert')
    expect(alert.textContent).toContain('Reading posts needs Publik API')
    expect(bizCalls(fake).filter(a => a[0] === 'read')).toHaveLength(0)

    // Typing bare @acme (Instagram) and clicking Read also blocks locally with zero read calls.
    const input = screen.getByPlaceholderText('Your website or @handle')
    await user.type(input, '@acme')
    await user.click(screen.getByRole('button', { name: /^read$/i }))
    await settle()
    expect(screen.getByRole('alert').textContent).toContain('Reading posts needs Publik API')
    expect(bizCalls(fake).filter(a => a[0] === 'read')).toHaveLength(0)

    // Website still reads cleanly under ollama.
    await user.clear(input)
    await user.type(input, 'northstar.example')
    await user.click(screen.getByRole('button', { name: /^read$/i }))
    await settle()
    expect(bizCalls(fake).filter(a => a[0] === 'read')).toHaveLength(1)
    expect(text()).toContain('Northstar Bakery')
  })

  it('BC1/BC5 input classifier identifies mobile.tiktok.com profile URLs as paid TikTok so the price is shown before click', () => {
    const mobile = classifyBusinessInput('https://mobile.tiktok.com/@northstar')
    expect(mobile.kind).toBe('tiktok')
    expect(mobile.paid).toBe(true)
  })
})

describe('BC3 Which profiles are offered, website discovery never auto-reads, reactive connect without restart', () => {
  it('BC3 offers connected IG/TikTok/YouTube accounts with known handles and skips not_connected, wrong_account, sign_in_again, or missing handles', async () => {
    const { fake, user } = await open(
      {
        setup: { has_gemini_key: true, onboarded: true },
        accounts: [
          { id: 'ig-ok', platform: 'instagram', handle: 'live_ig', state: 'connected', active: true, posting: false },
          { id: 'tt-ok', platform: 'tiktok', handle: 'live_tt', state: 'connected', active: true, posting: false },
          { id: 'yt-ok', platform: 'youtube', handle: 'live_yt', state: 'connected', active: true, posting: false },
          { id: 'ig-nc', platform: 'instagram', handle: 'not_conn_ig', state: 'not_connected', active: true, posting: false },
          { id: 'tt-wa', platform: 'tiktok', handle: 'wrong_tt', state: 'wrong_account', active: true, posting: false },
          { id: 'yt-re', platform: 'youtube', handle: 'reauth_yt', state: 'sign_in_again', active: true, posting: false },
          { id: 'ig-blank', platform: 'instagram', handle: '', state: 'connected', active: true, posting: false }
        ]
      },
      f => {
        wireBizMock(f, [])
      }
    )

    await user.click(tab('Home')!)
    await settle()

    await waitFor(() => {
      expect(offeredBox()).not.toBeNull()
    })
    const groupText = offeredBox()!.textContent ?? ''

    // Connected accounts with real handles are offered with their prices BEFORE click.
    expect(groupText).toContain('@live_ig')
    expect(groupText).toContain('@live_tt')
    expect(groupText).toContain('@live_yt')
    expect(groupText).toMatch(/up to \$0\.06/i)
    expect(groupText).toMatch(/free/i)

    // Non-connected / wrong_account / sign_in_again / empty handle accounts are NOT offered.
    expect(groupText).not.toContain('@not_conn_ig')
    expect(groupText).not.toContain('@wrong_tt')
    expect(groupText).not.toContain('@reauth_yt')
    expect(offeredChips()).toHaveLength(3)

    // Zero automatic read calls.
    expect(bizCalls(fake).filter(a => a[0] === 'read')).toHaveLength(0)
  })

  it('BC3 profiles linked from a read website are offered as one-click chips, deduped, and NEVER read or paid for by themselves', async () => {
    const webSource = makeWebsiteSource()
    const igSource = makeSocialSource()
    const { fake, user } = await open(
      {
        setup: { has_gemini_key: true, onboarded: true },
        accounts: [
          // Same handle as discovered from website -> must be deduped to a single chip.
          { id: 'ig-dup', platform: 'instagram', handle: 'northstar_ig', state: 'connected', active: true, posting: false }
        ]
      },
      f => {
        wireBizMock(f, [], (args, store) => {
          if (args[0] === 'read' && args[1] === 'northstar.example') {
            store.push(webSource)
            return { ok: true, source: webSource, sources: [...store], charge_micros: 0 }
          }
          if (args[0] === 'read' && args[1]?.includes('instagram.com/northstar_ig')) {
            store.push(igSource)
            return { ok: true, source: igSource, sources: [...store], charge_micros: 60000 }
          }
          return undefined
        })
      }
    )

    await user.click(tab('Home')!)
    await settle()

    // Read the website.
    const input = screen.getByPlaceholderText('Your website or @handle')
    await user.type(input, 'northstar.example')
    await user.click(screen.getByRole('button', { name: /^read$/i }))
    await settle()

    // Only the website was read (1 read call); discovered IG and YT were NEVER auto-read.
    expect(bizCalls(fake).filter(a => a[0] === 'read')).toHaveLength(1)

    const box = offeredBox()!
    expect(box).not.toBeNull()
    // Deduped: @northstar_ig appears as one chip, plus @northstar_yt from website.
    const igChips = within(box).getAllByRole('button', { name: /@northstar_ig/i })
    expect(igChips).toHaveLength(1)
    expect(igChips[0].textContent).toMatch(/up to \$0\.06/i)

    const ytChip = within(box).getByRole('button', { name: /@northstar_yt/i })
    expect(ytChip.textContent).toMatch(/free/i)

    // Clicking the IG chip explicitly triggers 1 paid read and removes it from offered chips once saved.
    await user.click(igChips[0])
    await settle()
    expect(bizCalls(fake).filter(a => a[0] === 'read')).toHaveLength(2)
    expect(within(offeredBox()!).queryByRole('button', { name: /@northstar_ig/i })).toBeNull()
  })

  it('BC3 a newly connected account appears as an offered profile immediately without a restart', async () => {
    const { fake, user } = await open(
      {
        setup: { has_gemini_key: true, onboarded: false },
        accounts: []
      },
      f => {
        wireBizMock(f, [])
      }
    )
    fake.signinHandle = 'zz_live_bakery'

    // Before connecting: no offered profile chips exist.
    expect(offeredBox()).toBeNull()

    // Connect Instagram on Onboarding without restarting or remounting the app.
    await press(user, /^instagram$/i)

    // As soon as sign-in completes, the new account appears in Offered Profiles automatically.
    await waitFor(
      () => {
        const box = offeredBox()
        expect(box).not.toBeNull()
        expect(box!.textContent).toContain('@zz_live_bakery')
        expect(box!.textContent).toMatch(/up to \$0\.06/i)
      },
      { timeout: 4000 }
    )

    // Connecting an account NEVER automatically reads its posts.
    expect(bizCalls(fake).filter(a => a[0] === 'read')).toHaveLength(0)
  })

  it('BC3 connected accounts with knownHandle=null are never offered using fallback display labels', () => {
    const offered = mergeOfferedProfiles(
      [
        { id: 'ig-unknown', platform: 'instagram', handle: 'fallback_label', knownHandle: null, state: 'connected' },
        { id: 'yt-known', platform: 'youtube', handle: 'Northstar Studio', knownHandle: 'https://www.youtube.com/@northstar', state: 'connected' }
      ],
      []
    )
    expect(offered).toHaveLength(1)
    expect(offered[0].id).toBe('youtube:northstar')
  })
})

describe('BC2 / BC7 / BC9 Optional non-blocking, true facts, errors, Read again, and Remove', () => {
  it('BC2 a slow or failing read never blocks picking a video, account sign-in, or Skip on Onboarding', async () => {
    let resolveSlow!: (v: any) => void
    const slowPromise = new Promise(r => {
      resolveSlow = r
    })

    const { fake, user } = await open(
      { setup: { has_gemini_key: true, onboarded: false } },
      f => {
        wireBizMock(f, [], args => {
          if (args[0] === 'read') return slowPromise
          return undefined
        })
      }
    )

    const input = screen.getByPlaceholderText('Your website or @handle')
    await user.type(input, 'slowsite.example')
    await user.click(screen.getByRole('button', { name: /^read$/i }))

    // While the read is still pending, video pick, account buttons, and Skip remain enabled.
    expect((screen.getByRole('button', { name: /pick video/i }) as HTMLButtonElement).disabled).toBe(false)
    expect((screen.getByRole('button', { name: /^instagram$/i }) as HTMLButtonElement).disabled).toBe(false)
    const skipBtn = screen.getByRole('button', { name: /^skip$/i }) as HTMLButtonElement
    expect(skipBtn.disabled).toBe(false)

    // Even after the read fails with an error, Skip still works immediately.
    resolveSlow({ ok: false, code: 'timeout', error: 'That page took more than 15 seconds to answer.' })
    await waitFor(() => {
      expect(screen.getByRole('alert').textContent).toContain('15 seconds')
    })
    await user.click(skipBtn)
    await settle()
    expect(fake.state.setup.onboarded).toBe(true)
  })

  it('BC7/BC5/BC9 Home shows real facts (no fake 0 views when missing), Read again price when stale, plain errors + 402 Add credit, and instant Remove', async () => {
    const eightDaysAgo = Math.floor(Date.now() / 1000) - 8 * 86400
    const staleSocial = makeSocialSource({
      id: 'instagram:stale_brand',
      handle: 'stale_brand',
      name: '@stale_brand',
      fetched_at: eightDaysAgo,
      best_post: {
        caption: 'Sourdough crumb breakdown',
        views: 48200,
        published_at: '2026-12-10T09:00:00Z'
      }
    })
    const missingViewsSocial = makeSocialSource({
      id: 'tiktok:noviews_brand',
      kind: 'tiktok',
      handle: 'noviews_brand',
      name: '@noviews_brand',
      posts_count: 4,
      best_post: {
        caption: 'Morning espresso workflow',
        views: null,
        published_at: '2026-12-22T09:00:00Z'
      },
      posts: [{ id: 't1', caption: 'Morning espresso workflow', views: null }]
    })

    const { fake, user } = await open(
      {
        setup: { has_gemini_key: true, onboarded: true },
        accounts: []
      },
      f => {
        wireBizMock(f, [staleSocial, missingViewsSocial], (args, store) => {
          if (args[0] === 'read' && args[1] === '@no_credit_acct') {
            return {
              ok: false,
              code: 'no_credit',
              error: 'Not enough Publik credit to read posts.',
              top_up_url: 'https://publikhq.com/billing'
            }
          }
          if (args[0] === 'refresh') {
            const refreshed = { ...staleSocial, fetched_at: Math.floor(Date.now() / 1000) }
            store[0] = refreshed
            return { ok: true, source: refreshed, sources: [...store], charge_micros: 60000 }
          }
          return undefined
        })
      }
    )

    await user.click(tab('Home')!)
    await settle()

    const list = await screen.findByRole('list', { name: /saved business sources/i })
    const listText = list.textContent ?? ''

    // BC7: Real facts shown: name, post count, best post, real view count.
    expect(listText).toContain('@stale_brand')
    expect(listText).toContain('12 posts')
    expect(listText).toContain('48,200 views')
    expect(listText).toContain('Sourdough crumb breakdown')

    // BC7: Missing views stays missing, NEVER shown as "0 views".
    expect(listText).toContain('@noviews_brand')
    expect(listText).toContain('4 posts')
    expect(listText).not.toMatch(/\b0\s+views\b/i)
    expect(formatRealViews(null)).toBeNull()
    expect(formatRealViews(undefined)).toBeNull()

    // BC5: Stale (>7d) paid source shows price BEFORE click on "Read again (up to $0.06)".
    const staleRefreshBtn = within(list).getByRole('button', { name: /read again \(up to \$0\.06\)/i })
    expect(staleRefreshBtn).toBeTruthy()
    await user.click(staleRefreshBtn)
    await settle()
    expect(bizCalls(fake).some(a => a[0] === 'refresh' && a.includes('instagram:stale_brand'))).toBe(true)

    // BC7/BC5: 402 error shows plain message and Add credit action, without saving broken source.
    const input = screen.getByPlaceholderText('Your website or @handle')
    await user.type(input, '@no_credit_acct')
    await user.click(screen.getByRole('button', { name: /^read$/i }))
    await settle()
    const alert = screen.getByRole('alert')
    expect(alert.textContent).toContain('Not enough Publik credit')
    expect(within(alert).getByRole('button', { name: /add credit/i })).toBeTruthy()

    // BC9: Remove deletes the source immediately.
    const removeBtns = within(list).getAllByRole('button', { name: /^remove$/i })
    await user.click(removeBtns[0])
    await settle()
    expect(bizCalls(fake).some(a => a[0] === 'remove' && a.includes('instagram:stale_brand'))).toBe(true)
    expect(screen.getByRole('list', { name: /saved business sources/i }).textContent).not.toContain('@stale_brand')

    // BC9: No API key ever appears in rendered DOM or outgoing business_context_tool args.
    expect(text()).not.toMatch(/pk_live_|sk-ant-|AIza/)
    expect(JSON.stringify(bizCalls(fake))).not.toMatch(/pk_live_|sk-ant-|AIza/)
  })

  it('BC1/BC5/BC7 adding multiple sources sequentially, fresh (<7d) Read again reuse notice, and plain error without Add credit', async () => {
    const webSource = makeWebsiteSource()
    const freshSocial = makeSocialSource({
      id: 'instagram:fresh_brand',
      handle: 'fresh_brand',
      name: '@fresh_brand',
      fetched_at: Math.floor(Date.now() / 1000) - 3600
    })

    const { fake, user } = await open(
      {
        setup: { has_gemini_key: true, onboarded: true },
        accounts: []
      },
      f => {
        wireBizMock(f, [], (args, store) => {
          if (args[0] === 'read' && args[1] === 'northstar.example') {
            store.push(webSource)
            return { ok: true, source: webSource, sources: [...store], charge_micros: 0 }
          }
          if (args[0] === 'read' && args[1] === '@fresh_brand') {
            store.push(freshSocial)
            return { ok: true, source: freshSocial, sources: [...store], charge_micros: 60000 }
          }
          if (args[0] === 'read' && args[1] === 'empty.example') {
            return { ok: false, code: 'nothing_useful', error: 'That page had nothing useful to read.' }
          }
          if (args[0] === 'refresh' && args.includes('instagram:fresh_brand')) {
            return { ok: true, reused: true, source: freshSocial, sources: [...store], charge_micros: 0 }
          }
          return undefined
        })
      }
    )

    await user.click(tab('Home')!)
    await settle()

    const input = screen.getByPlaceholderText('Your website or @handle')
    // Add source 1 (website)
    await user.type(input, 'northstar.example')
    await user.click(screen.getByRole('button', { name: /^read$/i }))
    await settle()
    // Add source 2 (Instagram)
    await user.type(input, '@fresh_brand')
    await user.click(screen.getByRole('button', { name: /^read$/i }))
    await settle()

    const list = screen.getByRole('list', { name: /saved business sources/i })
    expect(list.textContent).toContain('Northstar Bakery')
    expect(list.textContent).toContain('@fresh_brand')

    // Fresh (<7d) paid source button reads "Read again" (no price charge), and clicking shows reuse notice.
    const refreshBtns = within(list).getAllByRole('button', { name: /^read again$/i })
    expect(refreshBtns).toHaveLength(2)
    await user.click(refreshBtns[1])
    await settle()
    expect(text()).toMatch(/reused for 7 days/i)

    // Non-402 nothing_useful error displays plain alert with NO Add credit button and does not save.
    await user.type(input, 'empty.example')
    await user.click(screen.getByRole('button', { name: /^read$/i }))
    await settle()
    const alert = screen.getByRole('alert')
    expect(alert.textContent).toContain('nothing useful')
    expect(within(alert).queryByRole('button', { name: /add credit/i })).toBeNull()
    expect(within(screen.getByRole('list', { name: /saved business sources/i })).getAllByRole('listitem')).toHaveLength(2)
    expect(bizCalls(fake).filter(a => a[0] === 'read')).toHaveLength(3)
  })
})
