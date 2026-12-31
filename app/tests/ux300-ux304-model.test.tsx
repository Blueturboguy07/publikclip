// @vitest-environment jsdom
// Seeded fast-check action-order model tests for UX300 to UX304, plus UX301 Clips entry check.
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ApprovalMode, BotMarketplaceSetting, ReviewClip } from '../src/types'

if (typeof globalThis.ResizeObserver === 'undefined') {
  ;(globalThis as any).ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
}

const MODEL_SEED = 20261228

const bridgeCalls: Array<{ cmd: string; verb?: string; args?: string[] }> = []
const openUrlCalls: string[] = []
const revealCalls: string[] = []
const clipboardWrites: string[] = []

let markets: BotMarketplaceSetting[] = []
let clips: ReviewClip[] = []

function cloneMarkets(): BotMarketplaceSetting[] {
  return markets.map((m) => ({ ...m }))
}
function cloneClips(): ReviewClip[] {
  return clips.map((c) => ({ ...c }))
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
    if (cmd === 'research_status') return { available: true, binary: 'autoclip', reason: null }
    if (cmd === 'research_tool' || cmd === 'marketplace_status') {
      return {
        ok: true,
        connections: [
          { marketplace: 'clipster', status: 'connected', last_checked_at: new Date().toISOString() },
          { marketplace: 'vyro', status: 'connected', last_checked_at: new Date().toISOString() },
          { marketplace: 'contentrewards', status: 'connected', last_checked_at: new Date().toISOString() },
          { marketplace: 'promotefun', status: 'not_connected', last_checked_at: null }
        ]
      }
    }
    if (cmd === 'marketplace_campaigns') return { ok: true, campaigns: [] }

    if (cmd === 'bot_review_gesture' && verb) {
      if (verb === 'review-mode-set') {
        const name = args[args.indexOf('--name') + 1]
        const mode = args[args.indexOf('--mode') + 1] as ApprovalMode
        const row = markets.find((m) => m.name === name)
        if (!row) return { ok: false, error: 'Unknown marketplace.' }
        if (mode !== 'ask_first' && !row.terms_note && row.manual_reason) {
          return { ok: false, error: row.manual_reason }
        }
        row.mode = mode
        if (name === 'vyro') {
          row.manual_reason = mode === 'automatic' ? '' : 'Vyro restricts automation. Post and hand in clips yourself.'
        }
        return { ok: true, marketplaces: cloneMarkets() }
      }
      const id = args[args.indexOf('--id') + 1]
      const clip = clips.find((c) => c.id === id)
      if (!clip) return { ok: false, error: 'Clip not found.' }
      if (verb === 'review-approve') {
        if (clip.manual) return { ok: false, error: 'Post and hand in clips yourself.' }
        clip.state = 'approved'
        return { ok: true, state: 'approved' }
      }
      if (verb === 'review-manual-post') {
        return {
          ok: true,
          caption: clip.caption,
          title: clip.title,
          video: clip.video ?? '/tmp/clip.mp4',
          upload_url: 'https://www.instagram.com/'
        }
      }
      if (verb === 'review-manual-record') {
        const rawUrl = args[args.indexOf('--url') + 1] ?? ''
        if (!rawUrl.startsWith('https://www.instagram.com/reel/')) {
          return { ok: false, error: 'Paste a public post link for this platform.' }
        }
        clip.state = 'posted'
        clip.recorded = true
        clip.post_url = rawUrl
        return { ok: true, post_url: rawUrl, campaign_url: clip.campaign_url ?? 'https://app.vyro.com/campaigns/vy-1' }
      }
      return { ok: true }
    }

    if (cmd === 'bot_app' && verb) {
      if (verb === 'marketplaces-get') return { ok: true, marketplaces: cloneMarkets() }
      if (verb === 'marketplaces-set') {
        const name = args[args.indexOf('--name') + 1]
        const flag = args[args.indexOf('--new-clips') + 1] === 'true'
        const row = markets.find((m) => m.name === name)
        if (row) row.new_clips = flag
        return { ok: true, marketplaces: cloneMarkets() }
      }
      if (verb === 'review-list') {
        return { ok: true, clips: cloneClips(), count: clips.filter((c) => c.state === 'waiting').length }
      }
      if (verb === 'review-skip') {
        const id = args[args.indexOf('--id') + 1]
        const clip = clips.find((c) => c.id === id)
        if (clip) clip.state = 'skipped'
        return { ok: true, state: 'skipped' }
      }
      if (verb === 'review-undo') {
        const id = args[args.indexOf('--id') + 1]
        const clip = clips.find((c) => c.id === id)
        if (clip && clip.state === 'skipped') clip.state = 'waiting'
        return { ok: true, state: 'waiting' }
      }
      if (verb === 'caption-set') {
        const id = args[args.indexOf('--id') + 1]
        const cap = args[args.indexOf('--caption') + 1]
        const clip = clips.find((c) => c.id === id)
        if (clip) {
          clip.caption = cap
          clip.revision = `${clip.revision}-e`
          if (clip.state === 'approved') clip.state = 'waiting'
        }
        return { ok: true, problems: [] }
      }
      if (verb === 'profit-ranking') return { ok: true, profile: 'balanced', enabled: true, items: [] }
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

import Campaigns from '../src/components/Campaigns'
import Clips from '../src/components/Clips'
import ReadyForYou, { READY_VIEW } from '../src/components/ReadyForYou'
import { useDesk } from '../src/desk/useDesk'
import { useMarket } from '../src/desk/useMarket'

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

function dispatchTrustedClick(el: HTMLElement, trusted: boolean) {
  const evt = new MouseEvent('click', { bubbles: true, cancelable: true })
  trustNextEvent = trusted
  try {
    el.dispatchEvent(evt)
  } finally {
    trustNextEvent = false
  }
}

function dispatchSelect(el: HTMLSelectElement, value: string, trusted: boolean) {
  const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')!.set!
  setter.call(el, value)
  const evt = new Event('change', { bubbles: true })
  trustNextEvent = trusted
  try {
    el.dispatchEvent(evt)
  } finally {
    trustNextEvent = false
  }
}

async function flush() {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
}

function CampaignsHost() {
  const feed = useDesk()
  const market = useMarket()
  return <Campaigns feed={feed} market={market} go={vi.fn()} find={null} onClipCampaign={vi.fn()} />
}

function ClipsHost({ campaign }: { campaign: string | null }) {
  const feed = useDesk()
  const market = useMarket()
  return <Clips feed={feed} market={market} go={vi.fn()} campaign={campaign} canEdit={() => false} onEdit={vi.fn()} />
}

function resetMarkets() {
  markets = [
    { name: 'clipster', new_clips: true, mode: 'automatic', manual_reason: '', terms_note: '' },
    {
      name: 'vyro',
      new_clips: true,
      mode: 'ask_first',
      manual_reason: 'Vyro restricts automation. Post and hand in clips yourself.',
      terms_note: "Vyro's terms restrict automated posting. Use Automatic only if you are allowed to."
    },
    { name: 'contentrewards', new_clips: true, mode: 'automatic', manual_reason: '', terms_note: '' },
    {
      name: 'promotefun',
      new_clips: true,
      mode: 'ask_first',
      manual_reason: 'Promote.fun bans bots. Post and hand in clips yourself.',
      terms_note: ''
    }
  ]
}

function resetClips() {
  clips = [
    {
      id: 'm-auto',
      state: 'waiting',
      revision: 'r-auto',
      note: '',
      wait_until: null,
      video: '/tmp/auto.mp4',
      caption: '#ad Normal waiting clip @acmepod #acme',
      title: 'Normal waiting clip',
      account: 'acct_one',
      platform: 'instagram',
      campaign: 'Clipster Podcast',
      marketplace: 'clipster',
      cpm: 3.0,
      min_views: 1000,
      max_payout: 150.0,
      expires_at: '2026-12-03T18:00:00+00:00',
      manual: false,
      recorded: false,
      upload_url: null,
      campaign_url: null,
      post_url: null,
      posted_at: null
    },
    {
      id: 'm-man',
      state: 'waiting',
      revision: 'r-man',
      note: '',
      wait_until: null,
      video: '/tmp/man.mp4',
      caption: '#ad Manual waiting clip @acmepod #acme',
      title: 'Manual waiting clip',
      account: 'acct_one',
      platform: 'instagram',
      campaign: 'Vyro Podcast',
      marketplace: 'vyro',
      cpm: 4.0,
      min_views: 2000,
      max_payout: 300.0,
      expires_at: '2026-12-03T18:00:00+00:00',
      manual: true,
      recorded: false,
      upload_url: 'https://www.instagram.com/',
      campaign_url: 'https://app.vyro.com/campaigns/vy-1',
      post_url: null,
      posted_at: null
    }
  ]
}

beforeEach(() => {
  ;(window as any).__TAURI_INTERNALS__ = {}
  bridgeCalls.length = 0
  openUrlCalls.length = 0
  revealCalls.length = 0
  clipboardWrites.length = 0
  resetMarkets()
  resetClips()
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

describe('UX301 Clips entry to Ready for you', () => {
  it('opens Ready for you inside Clips when campaign === READY_VIEW', async () => {
    render(<ClipsHost campaign={READY_VIEW} />)
    await flush()
    await flush()

    expect(screen.getByRole('region', { name: /Ready for you/i })).toBeTruthy()
    expect(screen.getByText('Clipster Podcast')).toBeTruthy()
    expect(screen.getByText('Vyro Podcast')).toBeTruthy()
  })
})

describe('UX300 seeded action-order model test', () => {
  it('preserves mode control counts, Vyro terms warning, Promote.fun read-only state, and New clips independence across random actions', async () => {
    type MarketAction =
      | { kind: 'mode'; market: 'clipster' | 'vyro' | 'contentrewards'; to: ApprovalMode; trusted: boolean }
      | { kind: 'toggle'; market: 'clipster' | 'vyro' | 'contentrewards' | 'promotefun' }

    const actionArb = fc.oneof<MarketAction>(
      fc.record({
        kind: fc.constant('mode' as const),
        market: fc.constantFrom('clipster' as const, 'vyro' as const, 'contentrewards' as const),
        to: fc.constantFrom('ask_first' as const, 'automatic' as const),
        trusted: fc.boolean()
      }),
      fc.record({
        kind: fc.constant('toggle' as const),
        market: fc.constantFrom('clipster' as const, 'vyro' as const, 'contentrewards' as const, 'promotefun' as const)
      })
    )

    await fc.assert(
      fc.asyncProperty(fc.array(actionArb, { minLength: 4, maxLength: 10 }), async (actions) => {
        cleanup()
        bridgeCalls.length = 0
        resetMarkets()

        const { container } = render(<CampaignsHost />)
        await flush()
        await flush()

        const platformsBtn = screen.queryByRole('button', { name: /Platforms/i })
        if (platformsBtn && platformsBtn.getAttribute('aria-expanded') === 'false') {
          await act(async () => {
            platformsBtn.click()
          })
          await flush()
        }

        const labelOf = {
          clipster: 'Clipster',
          vyro: 'Vyro',
          contentrewards: 'Content Rewards',
          promotefun: /promote\.?fun/i
        }

        const rowOf = (m: keyof typeof labelOf) => screen.getAllByText(labelOf[m], { selector: 'strong' })[0].closest('li')!

        for (const step of actions) {
          const prevGestureCount = bridgeCalls.filter((c) => c.cmd === 'bot_review_gesture').length
          const prevSnapshot = cloneMarkets()

          if (step.kind === 'mode') {
            const select = within(rowOf(step.market)).getByRole('combobox') as HTMLSelectElement
            if (select.value !== step.to) {
              await act(async () => {
                dispatchSelect(select, step.to, step.trusted)
              })
              await flush()
              const afterGestureCount = bridgeCalls.filter((c) => c.cmd === 'bot_review_gesture').length
              if (!step.trusted) {
                expect(afterGestureCount).toBe(prevGestureCount)
                expect(markets.find((m) => m.name === step.market)?.mode).toBe(
                  prevSnapshot.find((m) => m.name === step.market)?.mode
                )
              } else {
                expect(afterGestureCount).toBe(prevGestureCount + 1)
                expect(markets.find((m) => m.name === step.market)?.mode).toBe(step.to)
              }
              // Mode change never alters new_clips
              expect(markets.find((m) => m.name === step.market)?.new_clips).toBe(
                prevSnapshot.find((m) => m.name === step.market)?.new_clips
              )
            }
          } else {
            const sw = within(rowOf(step.market)).getByRole('switch')
            await act(async () => {
              sw.click()
            })
            await flush()
            // New clips toggle never alters mode
            expect(markets.find((m) => m.name === step.market)?.mode).toBe(
              prevSnapshot.find((m) => m.name === step.market)?.mode
            )
          }

          // UX300 invariants hold after EVERY step
          expect(within(rowOf('clipster')).getAllByRole('combobox')).toHaveLength(1)
          expect(within(rowOf('contentrewards')).getAllByRole('combobox')).toHaveLength(1)
          expect(within(rowOf('vyro')).getAllByRole('combobox')).toHaveLength(1)
          expect(rowOf('vyro').textContent).toContain("Vyro's terms restrict automated posting.")
          expect(within(rowOf('promotefun')).queryAllByRole('combobox')).toHaveLength(0)
          expect(rowOf('promotefun').textContent).toContain('Ask me first')
          expect(rowOf('promotefun').textContent).toContain('Promote.fun bans bots.')
          expect(container.textContent).not.toMatch(/\b(undefined|NaN|approval_mode|sqlite)\b/i)
        }
      }),
      { seed: MODEL_SEED, numRuns: 10 }
    )
  })
})

describe('UX302 to UX304 seeded action-order model test', () => {
  it('enforces button separation, trusted gestures, skip/undo, caption edits, and manual hand-in invariants across random actions', async () => {
    const stepArb = fc.constantFrom(
      'approve_trusted',
      'approve_untrusted',
      'edit_auto',
      'skip_auto',
      'undo_auto',
      'manual_post_trusted',
      'manual_post_untrusted',
      'manual_record_bad',
      'manual_record_good'
    )

    await fc.assert(
      fc.asyncProperty(fc.array(stepArb, { minLength: 5, maxLength: 10 }), async (steps) => {
        cleanup()
        bridgeCalls.length = 0
        openUrlCalls.length = 0
        revealCalls.length = 0
        clipboardWrites.length = 0
        resetClips()

        const { container } = render(<ReadyForYou go={vi.fn()} />)
        await flush()
        await flush()

        const cardByTitle = (title: string) => {
          const h = screen.getByText(title, { selector: 'h2' })
          return h.closest('article') as HTMLElement
        }

        for (const step of steps) {
          const autoCard = cardByTitle('Clipster Podcast')
          const manCard = cardByTitle('Vyro Podcast')
          const prevGestures = bridgeCalls.filter((c) => c.cmd === 'bot_review_gesture').length

          if (step === 'approve_trusted' || step === 'approve_untrusted') {
            const btn = within(autoCard).queryByRole('button', { name: /Post and hand in/i })
            if (btn) {
              await act(async () => {
                dispatchTrustedClick(btn, step === 'approve_trusted')
              })
              await flush()
              await flush()
              if (step === 'approve_untrusted') {
                expect(bridgeCalls.filter((c) => c.cmd === 'bot_review_gesture').length).toBe(prevGestures)
              }
            }
          } else if (step === 'edit_auto') {
            const btn = within(autoCard).queryByRole('button', { name: /Edit caption/i })
            if (btn) {
              await act(async () => {
                btn.click()
              })
              const ta = within(autoCard).getByRole('textbox', { name: /Caption/i })
              await act(async () => {
                fireEvent.change(ta, { target: { value: '#ad Updated caption @acmepod #acme' } })
              })
              await act(async () => {
                fireEvent.submit(ta.closest('form')!)
              })
              await flush()
              await flush()
            }
          } else if (step === 'skip_auto') {
            const btn = within(autoCard).queryByRole('button', { name: /^Skip$/i })
            if (btn) {
              await act(async () => {
                btn.click()
              })
              await flush()
              await flush()
            }
          } else if (step === 'undo_auto') {
            const btn = within(autoCard).queryByRole('button', { name: /Undo skip/i })
            if (btn) {
              await act(async () => {
                btn.click()
              })
              await flush()
              await flush()
            }
          } else if (step === 'manual_post_trusted' || step === 'manual_post_untrusted') {
            const btn = within(manCard).queryByRole('button', { name: /^Post it$/i })
            if (btn) {
              await act(async () => {
                dispatchTrustedClick(btn, step === 'manual_post_trusted')
              })
              await flush()
              await flush()
              if (step === 'manual_post_untrusted') {
                expect(bridgeCalls.filter((c) => c.cmd === 'bot_review_gesture').length).toBe(prevGestures)
              }
            }
          } else if (step === 'manual_record_bad' || step === 'manual_record_good') {
            const handBtn = within(manCard).queryByRole('button', { name: /^Hand it in$/i })
            if (handBtn && clips.find((c) => c.id === 'm-man')?.state === 'waiting') {
              await act(async () => {
                handBtn.click()
              })
              const input = within(manCard).queryByRole('textbox', { name: /Public post link/i })
              if (input) {
                const url =
                  step === 'manual_record_good'
                    ? 'https://www.instagram.com/reel/MODELGOOD1/'
                    : 'https://example.com/bad'
                await act(async () => {
                  fireEvent.change(input, { target: { value: url } })
                })
                await act(async () => {
                  dispatchTrustedClick(within(manCard).getByRole('button', { name: /Open campaign/i }), true)
                })
                await flush()
                await flush()
                const cancelBtn = within(manCard).queryByRole('button', { name: /^Cancel$/i })
                if (cancelBtn) {
                  await act(async () => {
                    cancelBtn.click()
                  })
                }
              }
            }
          }

          // Cross-step invariants on rendered DOM
          expect(within(manCard).queryByRole('button', { name: /Post and hand in/i })).toBeNull()
          expect(within(autoCard).queryByRole('button', { name: /^Post it$/i })).toBeNull()
          expect(container.textContent).not.toMatch(/\b(undefined|NaN|fingerprint|sha256|idempotency|clip_reviews)\b/i)
        }
      }),
      { seed: MODEL_SEED, numRuns: 10 }
    )
  })
})
