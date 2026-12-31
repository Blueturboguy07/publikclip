// @vitest-environment jsdom
// UX301 (Entry), UX302 (Card facts), UX303 (Normal & manual actions),
// UX304 (States, errors, plain English, keyboard use, double-click safety, layout/overflow CSS).
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ReviewClip } from '../src/types'

if (typeof globalThis.ResizeObserver === 'undefined') {
  ;(globalThis as any).ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
}

const bridgeCalls: Array<{ cmd: string; verb?: string; args?: string[] }> = []
const openUrlCalls: string[] = []
const revealCalls: string[] = []
const clipboardWrites: string[] = []

let reviewClips: ReviewClip[] = []
let reviewListError = false
let captionProblems: string[] = []
let gestureHandler: ((verb: string, args: string[]) => Promise<any> | any) | null = null
let appHandler: ((verb: string, args: string[]) => Promise<any> | any) | null = null

function cloneClips(): ReviewClip[] {
  return reviewClips.map((c) => ({ ...c }))
}

function waitingCount(): number {
  return reviewClips.filter((c) => c.state === 'waiting').length
}

vi.mock('@tauri-apps/api/core', () => ({
  isTauri: () => true,
  convertFileSrc: (p: string) => `asset://${p}`,
  invoke: async (cmd: string, payload?: Record<string, unknown>) => {
    if (String(cmd).startsWith('plugin:event')) return 1
    const verb = typeof payload?.verb === 'string' ? payload.verb : undefined
    const args = Array.isArray(payload?.args) ? (payload.args as string[]) : []
    bridgeCalls.push({ cmd, verb, args })

    if (cmd === 'desk_read') {
      return {
        ok: true,
        source: 'local',
        status: {
          time: new Date().toISOString(),
          loop: { alive: true },
          paused: false,
          accounts: [],
          campaigns: [],
          posts: [],
          recent_posts: [],
          blocks: [],
          errors: [],
          needs_you: [],
          earnings: { paid_usd: 0, est_usd: 0, views: 0, posts: 0, tracked: 0 }
        }
      }
    }

    if (cmd === 'bot_review_gesture' && verb) {
      if (gestureHandler) return await gestureHandler(verb, args)
      const id = args[args.indexOf('--id') + 1]
      const clip = reviewClips.find((c) => c.id === id)
      if (!clip) return { ok: false, code: 'not_found', error: 'Clip not found.' }
      if (verb === 'review-approve') {
        clip.state = 'approved'
        return { ok: true, state: 'approved' }
      }
      if (verb === 'review-manual-post') {
        return {
          ok: true,
          caption: clip.caption,
          title: clip.title,
          video: clip.video ?? '/tmp/clip.mp4',
          upload_url: clip.upload_url ?? 'https://www.instagram.com/'
        }
      }
      if (verb === 'review-manual-record') {
        const rawUrl = args[args.indexOf('--url') + 1] ?? ''
        if (!rawUrl.startsWith('https://www.instagram.com/reel/')) {
          return { ok: false, code: 'bad_url', error: 'Paste a public post link for this platform.' }
        }
        clip.state = 'posted'
        clip.recorded = true
        clip.post_url = rawUrl
        clip.campaign_url = clip.campaign_url ?? 'https://app.vyro.com/campaigns/vy-1'
        return { ok: true, post_url: rawUrl, campaign_url: clip.campaign_url }
      }
      return { ok: true }
    }

    if (cmd === 'bot_app' && verb) {
      if (appHandler) return await appHandler(verb, args)
      if (verb === 'review-list') {
        if (reviewListError) return { ok: false, code: 'db_error', error: 'Database unavailable.' }
        return { ok: true, clips: cloneClips(), count: waitingCount() }
      }
      if (verb === 'review-skip') {
        const id = args[args.indexOf('--id') + 1]
        const clip = reviewClips.find((c) => c.id === id)
        if (clip) clip.state = 'skipped'
        return { ok: true, state: 'skipped' }
      }
      if (verb === 'review-undo') {
        const id = args[args.indexOf('--id') + 1]
        const clip = reviewClips.find((c) => c.id === id)
        if (clip) clip.state = 'waiting'
        return { ok: true, state: 'waiting' }
      }
      if (verb === 'caption-set') {
        if (captionProblems.length > 0) {
          return { ok: true, problems: [...captionProblems] }
        }
        const id = args[args.indexOf('--id') + 1]
        const cap = args[args.indexOf('--caption') + 1]
        const clip = reviewClips.find((c) => c.id === id)
        if (clip) {
          clip.caption = cap
          clip.revision = `${clip.revision}-edited`
          if (clip.state === 'approved') clip.state = 'waiting'
        }
        return { ok: true, problems: [] }
      }
      return { ok: true }
    }

    return { ok: true }
  }
}))

vi.mock('@tauri-apps/api/event', () => ({
  listen: async () => () => {}
}))

vi.mock('@tauri-apps/plugin-opener', () => ({
  openUrl: async (url: string) => {
    openUrlCalls.push(url)
  },
  revealItemInDir: async (path: string) => {
    revealCalls.push(path)
  }
}))

import Home from '../src/components/Home'
import ReadyForYou, { READY_VIEW } from '../src/components/ReadyForYou'
import { useDesk } from '../src/desk/useDesk'

let trustNextEvent = false
const origAddEventListener = EventTarget.prototype.addEventListener
const wrappedListeners = new WeakMap<EventListenerOrEventListenerObject, EventListener>()

EventTarget.prototype.addEventListener = function (
  type: string,
  listener: EventListenerOrEventListenerObject | null,
  options?: boolean | AddEventListenerOptions
) {
  if (!listener) return origAddEventListener.call(this, type, listener, options)
  let wrapped = wrappedListeners.get(listener)
  if (!wrapped) {
    wrapped = function (this: unknown, ev: Event) {
      const passed = trustNextEvent
        ? new Proxy(ev, {
            get(target, prop) {
              if (prop === 'isTrusted') return true
              const val = Reflect.get(target, prop, target)
              return typeof val === 'function' ? val.bind(target) : val
            }
          })
        : ev
      if (typeof listener === 'function') return listener.call(this, passed)
      return listener.handleEvent(passed)
    }
    wrappedListeners.set(listener, wrapped)
  }
  return origAddEventListener.call(this, type, wrapped, options)
}

function clickEl(el: HTMLElement, trusted: boolean) {
  const evt = new MouseEvent('click', { bubbles: true, cancelable: true })
  trustNextEvent = trusted
  try {
    el.dispatchEvent(evt)
  } finally {
    trustNextEvent = false
  }
}

function makeClip(overrides: Partial<ReviewClip> = {}): ReviewClip {
  return {
    id: 'clip-101',
    state: 'waiting',
    revision: 'rev-101',
    note: '',
    wait_until: null,
    video: '/tmp/clips/clip-101.mp4',
    caption: '#ad He quit his job to build this.\n\n@acmepod\n#acme #podcast',
    title: 'He quit his job to build this',
    account: 'founder_clips',
    platform: 'instagram',
    campaign: 'Daily Founder Podcast',
    marketplace: 'clipster',
    cpm: 3.0,
    min_views: 1000,
    max_payout: 200.0,
    expires_at: '2026-12-03T18:00:00+00:00',
    manual: false,
    recorded: false,
    upload_url: null,
    campaign_url: null,
    post_url: null,
    posted_at: null,
    ...overrides
  }
}

async function flush() {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
}

function HomeHost({ go }: { go: (screen: any) => void }) {
  const feed = useDesk()
  return <Home feed={feed} go={go} canEdit={() => false} onEdit={vi.fn()} />
}

const JARGON_PATTERNS = [
  /\bfingerprint\b/i,
  /\bsha-?256\b/i,
  /\bidempotency\b/i,
  /\bsqlite\b/i,
  /\bclip_reviews\b/i,
  /\bapproval_mode\b/i,
  /\bkv_get\b/i,
  /\btraceback\b/i,
  /\bundefined\b/,
  /\bNaN\b/
]

function expectPlainEnglish(container: HTMLElement) {
  const text = container.textContent ?? ''
  for (const pat of JARGON_PATTERNS) {
    expect(text).not.toMatch(pat)
  }
}

beforeEach(() => {
  ;(window as any).__TAURI_INTERNALS__ = {}
  bridgeCalls.length = 0
  openUrlCalls.length = 0
  revealCalls.length = 0
  clipboardWrites.length = 0
  reviewClips = []
  reviewListError = false
  captionProblems = []
  gestureHandler = null
  appHandler = null
  Object.defineProperty(navigator, 'clipboard', {
    configurable: true,
    value: {
      writeText: async (text: string) => {
        clipboardWrites.push(text)
      }
    }
  })
})

afterEach(cleanup)

// ---------------------------------------------------------------------------
// UX301: Entry on Home
// ---------------------------------------------------------------------------

describe('UX301 entry on Home', () => {
  it('hides Ready for you on Home when waiting count is 0', async () => {
    reviewClips = []
    const go = vi.fn()
    render(<HomeHost go={go} />)
    await flush()
    await flush()

    expect(screen.queryByTestId('home-ready-need')).toBeNull()
    expect(screen.queryByRole('button', { name: /Ready for you/i })).toBeNull()
  })

  it('shows Ready for you once with the waiting count and opens READY_VIEW on click', async () => {
    reviewClips = [
      makeClip({ id: 'c1', state: 'waiting' }),
      makeClip({ id: 'c2', state: 'waiting' }),
      makeClip({ id: 'c3', state: 'approved' })
    ]
    const go = vi.fn()
    const { unmount } = render(<HomeHost go={go} />)
    await flush()
    await flush()

    const rows = screen.getAllByTestId('home-ready-need')
    expect(rows).toHaveLength(1)
    expect(rows[0].textContent).toContain('2 clips ready for you')

    const button = within(rows[0]).getByRole('button', { name: /Ready for you/i })
    await act(async () => {
      button.click()
    })
    expect(go).toHaveBeenCalledWith('clips', READY_VIEW)
    unmount()

    reviewClips = [
      makeClip({ id: 'c1', state: 'waiting' }),
      makeClip({ id: 'c2', state: 'waiting' }),
      makeClip({ id: 'c3', state: 'waiting' }),
      makeClip({ id: 'c4', state: 'waiting' }),
      makeClip({ id: 'c5', state: 'approved' })
    ]
    const goUpdated = vi.fn()
    render(<HomeHost go={goUpdated} />)
    await flush()
    await flush()

    const updatedRows = screen.getAllByTestId('home-ready-need')
    expect(updatedRows).toHaveLength(1)
    expect(updatedRows[0].textContent).toContain('4 clips ready for you')
    expect(updatedRows[0].textContent).not.toContain('2 clips ready for you')

    const updatedButton = within(updatedRows[0]).getByRole('button', { name: /Ready for you/i })
    await act(async () => {
      updatedButton.click()
    })
    expect(goUpdated).toHaveBeenCalledWith('clips', READY_VIEW)
  })
})

// ---------------------------------------------------------------------------
// UX302: Card facts
// ---------------------------------------------------------------------------

describe('UX302 review card facts', () => {
  it('displays video preview, checked caption, account, platform, marketplace, campaign, CPM, min views, payout cap, and expiry', async () => {
    reviewClips = [makeClip()]
    const { container } = render(<ReadyForYou go={vi.fn()} />)
    await flush()
    await flush()

    const video = container.querySelector('video')
    expect(video).not.toBeNull()
    expect(video!.getAttribute('src')).toBe('asset:///tmp/clips/clip-101.mp4')
    expect(video!.hasAttribute('controls')).toBe(true)
    expect(video!.getAttribute('aria-label')).toContain('Daily Founder Podcast')

    expect(screen.getByText('Daily Founder Podcast')).toBeTruthy()
    expect(container.textContent).toContain('Clipster')
    expect(container.textContent).toContain('Instagram')
    expect(container.textContent).toContain('@founder_clips')
    expect(container.textContent).toContain('$3.00 per 1,000 views')
    expect(container.textContent).toContain('1,000 views to earn')
    expect(container.textContent).toContain('Up to $200.00')
    expect(container.textContent).toContain('Use by')
    expect(container.querySelector('.review-caption')?.textContent).toContain('#ad He quit his job to build this.')
    expectPlainEnglish(container)
  })

  it('omits absent optional pay fields cleanly with no null, NaN, or undefined', async () => {
    reviewClips = [makeClip({ cpm: null, min_views: 0, max_payout: null, video: null })]
    const { container } = render(<ReadyForYou go={vi.fn()} />)
    await flush()
    await flush()

    expect(container.querySelector('video')).toBeNull()
    expect(container.textContent).not.toContain('per 1,000 views')
    expect(container.textContent).not.toContain('views to earn')
    expect(container.textContent).not.toContain('Up to')
    expect(container.textContent).not.toContain('null')
    expectPlainEnglish(container)
  })
})

// ---------------------------------------------------------------------------
// UX303: Normal ask-first actions + double-click safety + untrusted rejection
// ---------------------------------------------------------------------------

describe('UX303 normal ask-first actions', () => {
  it('approves via bot_review_gesture on trusted click, blocks double-clicks while in flight, and refuses untrusted clicks', async () => {
    reviewClips = [makeClip({ id: 'c-norm', revision: 'rev-norm', manual: false })]
    let resolveApprove!: (v: any) => void
    gestureHandler = (verb) => {
      if (verb === 'review-approve') {
        return new Promise((res) => {
          resolveApprove = res
        })
      }
      return { ok: true }
    }

    render(<ReadyForYou go={vi.fn()} />)
    await flush()
    await flush()

    // Person-led buttons must NOT appear on a normal card
    expect(screen.queryByRole('button', { name: /^Post it$/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /^Hand it in$/i })).toBeNull()

    const approveBtn = screen.getByRole('button', { name: /Post and hand in/i }) as HTMLButtonElement

    // 1. Untrusted click is rejected locally without touching bot_review_gesture
    await act(async () => {
      clickEl(approveBtn, false)
    })
    await flush()
    expect(bridgeCalls.filter((c) => c.cmd === 'bot_review_gesture')).toHaveLength(0)
    expect(screen.getByRole('alert').textContent).toContain('Use the button in PublikClip.')

    // 2. Rapid double trusted click sends ONLY ONE bot_review_gesture call
    await act(async () => {
      clickEl(approveBtn, true)
      clickEl(approveBtn, true)
    })
    expect(approveBtn.disabled).toBe(true)
    const calls = bridgeCalls.filter((c) => c.cmd === 'bot_review_gesture' && c.verb === 'review-approve')
    expect(calls).toHaveLength(1)
    expect(calls[0].args).toEqual(['--id', 'c-norm', '--revision', 'rev-norm'])

    // Resolve the in-flight approval and verify approved state renders
    reviewClips[0].state = 'approved'
    await act(async () => {
      resolveApprove({ ok: true, state: 'approved' })
    })
    await flush()
    await flush()
    expect(screen.getByText(/Approved\. Waiting to post\./i)).toBeTruthy()
  })

  it('supports Edit caption -> Save caption (including rule problems) and Skip -> Undo skip', async () => {
    reviewClips = [makeClip({ id: 'c-edit', state: 'approved', caption: '#ad Old caption @acmepod #acme' })]
    render(<ReadyForYou go={vi.fn()} />)
    await flush()
    await flush()

    // Open Edit caption on an approved card
    await act(async () => {
      screen.getByRole('button', { name: /Edit caption/i }).click()
    })
    const textarea = screen.getByRole('textbox', { name: /Caption/i }) as HTMLTextAreaElement
    expect(textarea.value).toBe('#ad Old caption @acmepod #acme')

    // First attempt with a rule violation keeps editor open and shows plain problem
    captionProblems = ['Add #ad to disclose paid clip']
    await act(async () => {
      fireEvent.change(textarea, { target: { value: 'Missing disclosure' } })
    })
    await act(async () => {
      fireEvent.submit(textarea.closest('form')!)
    })
    await flush()
    expect(screen.getByRole('alert').textContent).toContain('Add #ad to disclose paid clip')
    expect(screen.getByRole('textbox', { name: /Caption/i })).toBeTruthy()

    // Valid save clears approval back to waiting
    captionProblems = []
    await act(async () => {
      fireEvent.change(textarea, { target: { value: '#ad Fresh caption @acmepod #acme' } })
    })
    await act(async () => {
      fireEvent.submit(textarea.closest('form')!)
    })
    await flush()
    await flush()

    expect(bridgeCalls.some((c) => c.cmd === 'bot_app' && c.verb === 'caption-set')).toBe(true)
    expect(screen.getByRole('button', { name: /Post and hand in/i })).toBeTruthy()

    // Skip -> shows Skipped + Undo skip -> Undo skip restores waiting
    await act(async () => {
      screen.getByRole('button', { name: /^Skip$/i }).click()
    })
    await flush()
    await flush()
    expect(screen.queryByRole('button', { name: /Post and hand in/i })).toBeNull()
    expect(screen.getByRole('button', { name: /Undo skip/i })).toBeTruthy()

    await act(async () => {
      screen.getByRole('button', { name: /Undo skip/i }).click()
    })
    await flush()
    await flush()
    expect(screen.getByRole('button', { name: /Post and hand in/i })).toBeTruthy()
  })
})

// ---------------------------------------------------------------------------
// UX303: Person-led (manual) flow
// ---------------------------------------------------------------------------

describe('UX303 person-led manual actions', () => {
  it('runs Post it (copy caption, open official site, reveal file) and Hand it in -> Open campaign', async () => {
    reviewClips = [
      makeClip({
        id: 'c-man',
        revision: 'rev-man',
        marketplace: 'vyro',
        manual: true,
        video: '/tmp/clips/vyro-clip.mp4',
        caption: '#ad Vyro caption @acmepod #acme',
        upload_url: 'https://www.instagram.com/',
        campaign_url: 'https://app.vyro.com/campaigns/vy-1'
      })
    ]
    const { container } = render(<ReadyForYou go={vi.fn()} />)
    await flush()
    await flush()

    // Must NOT show Post and hand in on a manual card
    expect(screen.queryByRole('button', { name: /Post and hand in/i })).toBeNull()
    const selfBtn = screen.getByRole('button', { name: /^Post it$/i })

    // Untrusted click must NOT call bridge, clipboard, reveal, or openUrl
    await act(async () => {
      clickEl(selfBtn, false)
    })
    await flush()
    expect(bridgeCalls.filter((c) => c.cmd === 'bot_review_gesture')).toHaveLength(0)
    expect(clipboardWrites).toHaveLength(0)
    expect(revealCalls).toHaveLength(0)
    expect(openUrlCalls).toHaveLength(0)

    // Trusted click on Post it
    await act(async () => {
      clickEl(selfBtn, true)
    })
    await flush()
    await flush()

    expect(bridgeCalls.filter((c) => c.cmd === 'bot_review_gesture' && c.verb === 'review-manual-post')).toHaveLength(1)
    expect(clipboardWrites).toEqual(['#ad Vyro caption @acmepod #acme'])
    expect(openUrlCalls).toEqual(['https://www.instagram.com/'])
    expect(revealCalls).toEqual(['/tmp/clips/vyro-clip.mp4'])
    expect(container.textContent).toContain('Caption copied. Choose Create on Instagram.')

    // Hand it in -> paste public post link -> Open campaign
    await act(async () => {
      screen.getByRole('button', { name: /^Hand it in$/i }).click()
    })
    const urlInput = screen.getByRole('textbox', { name: /Public post link/i }) as HTMLInputElement
    const openCampBtn = screen.getByRole('button', { name: /Open campaign/i }) as HTMLButtonElement
    expect(openCampBtn.disabled).toBe(true)

    await act(async () => {
      fireEvent.change(urlInput, { target: { value: 'https://www.instagram.com/reel/UX303MAN1/' } })
    })
    expect(openCampBtn.disabled).toBe(false)

    // Untrusted click on Open campaign does nothing
    await act(async () => {
      clickEl(openCampBtn, false)
    })
    await flush()
    expect(bridgeCalls.filter((c) => c.verb === 'review-manual-record')).toHaveLength(0)

    // Trusted click on Open campaign records link, copies canonical URL, and opens campaign page
    await act(async () => {
      clickEl(openCampBtn, true)
    })
    await flush()
    await flush()

    expect(bridgeCalls.filter((c) => c.cmd === 'bot_review_gesture' && c.verb === 'review-manual-record')).toHaveLength(1)
    expect(clipboardWrites.at(-1)).toBe('https://www.instagram.com/reel/UX303MAN1/')
    expect(openUrlCalls.at(-1)).toBe('https://app.vyro.com/campaigns/vy-1')
    expect(screen.getByText('Posted')).toBeTruthy()

    // Hand it in on posted manual card copies link and re-opens campaign page; View post opens post_url
    const handInAgainBtn = screen.getByRole('button', { name: /^Hand it in$/i })
    await act(async () => {
      handInAgainBtn.click()
    })
    await flush()
    expect(clipboardWrites.at(-1)).toBe('https://www.instagram.com/reel/UX303MAN1/')
    expect(openUrlCalls.at(-1)).toBe('https://app.vyro.com/campaigns/vy-1')
    const viewPostBtn = screen.getByRole('button', { name: /View post/i })
    await act(async () => {
      viewPostBtn.click()
    })
    await flush()
    expect(openUrlCalls.at(-1)).toBe('https://www.instagram.com/reel/UX303MAN1/')
    expectPlainEnglish(container)
  })

  it('shows plain error when pasted manual link is rejected by the bot', async () => {
    reviewClips = [
      makeClip({
        id: 'c-badlink',
        manual: true,
        marketplace: 'promotefun',
        campaign_url: 'https://promote.fun/campaigns/pf-1'
      })
    ]
    render(<ReadyForYou go={vi.fn()} />)
    await flush()
    await flush()

    await act(async () => {
      screen.getByRole('button', { name: /^Hand it in$/i }).click()
    })
    const urlInput = screen.getByRole('textbox', { name: /Public post link/i })
    await act(async () => {
      fireEvent.change(urlInput, { target: { value: 'https://promote.fun/campaigns/pf-1' } })
    })
    await act(async () => {
      clickEl(screen.getByRole('button', { name: /Open campaign/i }), true)
    })
    await flush()

    expect(screen.getByRole('alert').textContent).toContain('Paste a public post link for this platform.')
    expect(openUrlCalls).toHaveLength(0)
  })

  it('blocks double-clicks on Post it while review-manual-post is in flight', async () => {
    reviewClips = [makeClip({ id: 'c-dbl', manual: true, marketplace: 'vyro', campaign_url: 'https://app.vyro.com/campaigns/v1' })]
    let resolvePost!: (v: any) => void
    gestureHandler = (verb) => {
      if (verb === 'review-manual-post') {
        return new Promise((res) => {
          resolvePost = res
        })
      }
      return { ok: true }
    }

    render(<ReadyForYou go={vi.fn()} />)
    await flush()
    await flush()

    const btn = screen.getByRole('button', { name: /^Post it$/i }) as HTMLButtonElement
    await act(async () => {
      clickEl(btn, true)
      clickEl(btn, true)
    })
    expect(btn.disabled).toBe(true)
    expect(bridgeCalls.filter((c) => c.verb === 'review-manual-post')).toHaveLength(1)

    await act(async () => {
      resolvePost({ ok: true, caption: '#ad c', title: 't', video: '/tmp/v.mp4', upload_url: 'https://www.instagram.com/' })
    })
    await flush()
  })
})

// ---------------------------------------------------------------------------
// UX304: All states, expired outcome, empty/error states, keyboard, CSS overflow
// ---------------------------------------------------------------------------

describe('UX304 states, outcomes, errors, keyboard, and layout safety', () => {
  it('renders approved (with wait_until), posting, posted, and expired outcomes cleanly in the same list', async () => {
    reviewClips = [
      makeClip({ id: 's-appr', state: 'approved', wait_until: '2026-12-02T14:00:00+00:00', campaign: 'Camp Approved' }),
      makeClip({ id: 's-post', state: 'posting', campaign: 'Camp Posting' }),
      makeClip({ id: 's-done', state: 'posted', campaign: 'Camp Posted' }),
      makeClip({ id: 's-exp', state: 'expired', note: 'This clip expired.', campaign: 'Morning Podcast Clip' })
    ]
    const { container } = render(<ReadyForYou go={vi.fn()} />)
    await flush()
    await flush()

    const cards = Array.from(container.querySelectorAll('article.review-card'))
    expect(cards).toHaveLength(4)

    expect(cards[0].textContent).toContain('Approved. Posting after')
    expect(within(cards[0] as HTMLElement).queryByRole('button', { name: /Post and hand in/i })).toBeNull()

    expect(cards[1].textContent).toContain('Posting')

    expect(cards[2].textContent).toContain('Posted')

    // UX304: The same list shows posted and expired outcomes (campaign name does not contain 'expired')
    expect(cards[3].textContent).toMatch(/expired/i)
    expect(within(cards[3] as HTMLElement).queryByRole('button', { name: /Post and hand in/i })).toBeNull()

    expectPlainEnglish(container)
  })

  it('shows an Expired status label for state=expired even when note is empty', async () => {
    reviewClips = [makeClip({ id: 's-exp-empty', state: 'expired', note: '', campaign: 'Morning Podcast Clip' })]
    const { container } = render(<ReadyForYou go={vi.fn()} />)
    await flush()
    await flush()

    const card = container.querySelector('article.review-card') as HTMLElement
    expect(card).not.toBeNull()
    expect(card.textContent).toMatch(/expired/i)
  })

  it('shows empty state when list is empty and plain error when review-list fails', async () => {
    reviewClips = []
    const { unmount } = render(<ReadyForYou go={vi.fn()} />)
    await flush()
    await flush()
    expect(screen.getByText(/No clips waiting for you/i)).toBeTruthy()
    unmount()

    reviewListError = true
    const { unmount: unmountErr } = render(<ReadyForYou go={vi.fn()} />)
    await flush()
    await flush()
    expect(screen.getByRole('alert').textContent).toContain('Database unavailable.')
    unmountErr()

    appHandler = async (verb) => {
      if (verb === 'review-list') throw new Error('IPC offline')
      return { ok: true }
    }
    render(<ReadyForYou go={vi.fn()} />)
    await flush()
    await flush()
    expect(screen.getByRole('alert').textContent).toContain('Could not read clips from the bot.')
  })

  it('protects against horizontal overflow and overlap at narrow window sizes in ready-for-you.css', () => {
    const css = readFileSync(resolve(__dirname, '../src/components/ready-for-you.css'), 'utf8')
    expect(css).toContain('min-width: 0')
    expect(css).toContain('overflow-wrap: anywhere')
    expect(css).toContain('flex-wrap: wrap')
  })
})
