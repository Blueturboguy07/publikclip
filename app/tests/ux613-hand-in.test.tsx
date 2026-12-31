// @vitest-environment jsdom
// Independent UI and real-bot tests for UX613, UX614, UX615 (hand-in review card actions).
import { execFileSync } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import ReadyForYou, { useReviewList } from '../src/components/ReadyForYou'
import type { ReviewClip, ReviewList } from '../src/types'
import { askBot, createTempBotHomes, resolveBotPython, type TempBotHomes } from './wire/desktop-bridge'
import { installJsdomPolyfills } from './wire/ui-kit'

installJsdomPolyfills()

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
              if (prop === "isTrusted") return true
              const val = Reflect.get(target, prop, target)
              return typeof val === "function" ? val.bind(target) : val
            }
          })
        : ev
      if (typeof listener === "function") return listener.call(this, passed)
      return listener.handleEvent(passed)
    }
    wrappedListeners.set(listener, wrapped)
  }
  return origAddEventListener.call(this, type, wrapped, options)
}

interface BridgeCall {
  cmd: string
  verb?: string
  args?: string[]
  raw?: Record<string, unknown>
}

interface ReviewBotBridge {
  homes: TempBotHomes
  calls: BridgeCall[]
  openedUrls: string[]
  copiedTexts: string[]
  installClipboardSpy: () => void
  setBotHook: (hook: ((verb: string, args: string[]) => Promise<Record<string, unknown> | null> | Record<string, unknown> | null) | null) => void
  cleanup: () => void
}

function installReviewBridge(): ReviewBotBridge {
  const homes = createTempBotHomes('pc-ux613-')
  const calls: BridgeCall[] = []
  const openedUrls: string[] = []
  const copiedTexts: string[] = []
  let botHook: ((verb: string, args: string[]) => Promise<Record<string, unknown> | null> | Record<string, unknown> | null) | null = null

  const installClipboardSpy = () => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: async (text: string) => {
          copiedTexts.push(text)
        }
      }
    })
  }
  installClipboardSpy()

  const w = window as unknown as Record<string, unknown>
  w.isTauri = true
  w.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: () => {} }
  w.__TAURI_INTERNALS__ = {
    metadata: { currentWindow: { label: 'main' }, currentWebview: { label: 'main', windowLabel: 'main' } },
    async invoke(cmd: string, rawArgs?: Record<string, unknown>) {
      const raw = rawArgs ?? {}
      if (cmd === 'plugin:event|listen') return 1
      if (cmd === 'plugin:event|unlisten') return null
      if (cmd === 'plugin:opener|open_url') {
        openedUrls.push(String(raw.url ?? ''))
        calls.push({ cmd, raw })
        return null
      }
      if (cmd === 'plugin:opener|reveal_item_in_dir') {
        calls.push({ cmd, raw })
        return null
      }
      if (cmd === 'bot_app' || cmd === 'bot_review_gesture') {
        const verb = String(raw.verb ?? '')
        const args = Array.isArray(raw.args) ? raw.args.map(String) : []
        calls.push({ cmd, verb, args, raw })
        if (botHook) {
          const overridden = await botHook(verb, args)
          if (overridden !== null) return overridden
        }
        const res = await askBot(homes, verb, args)
        return res.json
      }
      calls.push({ cmd, raw })
      return null
    },
    transformCallback() {
      return 1
    },
    convertFileSrc(p: string) {
      return p
    }
  }

  return {
    homes,
    calls,
    openedUrls,
    copiedTexts,
    installClipboardSpy,
    setBotHook(hook) {
      botHook = hook
    },
    cleanup() {
      delete w.__TAURI_INTERNALS__
      delete w.__TAURI_EVENT_PLUGIN_INTERNALS__
      delete w.isTauri
      homes.cleanup()
    }
  }
}

function ReadyHost() {
  const { data, error, refresh } = useReviewList()
  return <ReadyForYou data={data} error={error} refresh={refresh} onBack={() => {}} />
}

async function seedPostedPastedClip(
  homes: TempBotHomes,
  opts: {
    source?: 'promotefun' | 'tryshoot'
    campaignUrl: string
    title: string
    clipId: string
    postUrl: string
    endCampaign?: boolean
  }
): Promise<{ campaignId: string; clipId: string }> {
  const acct = await askBot(homes, 'account-add', ['--platform', 'youtube', '--handle', 'clipper1'])
  expect(acct.json.ok).toBe(true)
  const accountId = String(acct.json.id ?? (acct.json.account as Record<string, unknown> | undefined)?.id ?? 'yt_clipper1')

  const add = await askBot(homes, 'campaign-add', [
    `--source=${opts.source ?? 'promotefun'}`,
    `--url=${opts.campaignUrl}`,
    `--title=${opts.title}`,
    '--platforms=youtube',
    '--rules=Clip funny moments from our founder interviews with clear subtitles and honest framing.',
    '--cpm=3.00'
  ])
  expect(add.json.ok).toBe(true)
  const campaignId = String(add.json.id)

  const joinAns = await askBot(homes, 'campaign-joined', ['--id', campaignId])
  expect(joinAns.json.ok).toBe(true)

  const dbPath = join(homes.autoclipHome, 'state.db')
  const py = resolveBotPython()
  execFileSync(py, [
    '-c',
    `
import sqlite3, sys
from datetime import datetime, timedelta, timezone
db_path, clip_id, camp_id, acct_id, post_url = sys.argv[1:6]
now = datetime.now(timezone.utc)
now_iso = now.isoformat()
exp_iso = (now + timedelta(days=2)).isoformat()
conn = sqlite3.connect(db_path)
conn.execute(
    "INSERT INTO clips(id, campaign_id, source_sha256, path, json, score, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'ready', ?)",
    (clip_id, camp_id, 'sha1', '/tmp/nonexistent-clip.mp4', '{"title": "Posted Highlight"}', 85.0, now_iso),
)
conn.execute(
    "INSERT INTO clip_reviews(clip_id, account_id, expires_at, state, note, post_url, posted_at) VALUES (?, ?, ?, 'posted', '', ?, ?)",
    (clip_id, acct_id, exp_iso, post_url, now_iso),
)
conn.execute(
    "INSERT INTO posts(clip_id, account_id, platform, idempotency_key, status, post_url, post_id, verified_public, posted_at) VALUES (?, ?, 'youtube', ?, 'published', ?, 'vid123', 1, ?)",
    (clip_id, acct_id, f'idem-{clip_id}', post_url, now_iso),
)
conn.commit()
conn.close()
`,
    dbPath,
    opts.clipId,
    campaignId,
    accountId,
    opts.postUrl
  ])

  if (opts.endCampaign) {
    const ended = await askBot(homes, 'campaign-end', ['--id', campaignId])
    expect(ended.json.ok).toBe(true)
  }

  return { campaignId, clipId: opts.clipId }
}

function makeClip(overrides: Partial<ReviewClip> = {}): ReviewClip {
  return {
    id: 'clip-1',
    state: 'posted',
    revision: 'rev-1',
    note: '',
    wait_until: null,
    video: null,
    caption: 'Watch this highlight clip.',
    title: 'Highlight Clip',
    account: '@clipper1',
    platform: 'youtube',
    campaign: 'Creator Pasted Campaign',
    marketplace: 'promotefun',
    cpm: 3,
    min_views: 5000,
    max_payout: 250,
    expires_at: new Date(Date.now() + 86_400_000).toISOString(),
    manual: false,
    recorded: true,
    needs_you: null,
    manual_steps: [],
    upload_url: null,
    campaign_url: 'https://promote.fun/campaigns/handin-1',
    post_url: 'https://youtube.com/shorts/pub123',
    posted_at: new Date().toISOString(),
    hand_in_required: true,
    handed_in: false,
    ...overrides
  }
}

let bridge: ReviewBotBridge | null = null

beforeEach(() => {
  bridge = installReviewBridge()
})

afterEach(() => {
  cleanup()
  bridge?.cleanup()
  bridge = null
})

describe('UX613, UX614, UX615: Hand-in actions on ReadyForYou review cards', () => {
  it('UX613 UX614: for posted hand_in_required and not handed_in, Copy post link and Open campaign cause zero mutations, and I handed it in calls campaign-handed-in once and removes card immediately', async () => {
    const user = userEvent.setup()
    bridge!.installClipboardSpy()

    const campaignUrl = 'https://promote.fun/campaigns/handin-real'
    const postUrl = 'https://youtube.com/shorts/real-post-1'
    const { clipId } = await seedPostedPastedClip(bridge!.homes, {
      source: 'promotefun',
      campaignUrl,
      title: 'Hand-In Real Campaign',
      clipId: 'clip-real-1',
      postUrl
    })

    render(<ReadyHost />)

    const copyBtn = await screen.findByRole('button', { name: 'Copy post link' }, { timeout: 15_000 })
    const openBtn = screen.getByRole('button', { name: 'Open campaign' }) as HTMLButtonElement
    const handInBtn = screen.getByRole('button', { name: 'I handed it in' }) as HTMLButtonElement

    const mutVerbs = new Set(['campaign-handed-in', 'campaign-add', 'campaign-end', 'campaign-joined', 'campaign-set', 'review-approve', 'review-manual-record'])
    const mutBefore = bridge!.calls.filter((c) => c.verb && mutVerbs.has(c.verb)).length

    await user.click(copyBtn)
    await waitFor(() => expect(bridge!.copiedTexts).toEqual([postUrl]))
    await waitFor(() => expect(openBtn.disabled).toBe(false), { timeout: 15_000 })

    await user.click(openBtn)
    await waitFor(() => expect(bridge!.openedUrls).toEqual([campaignUrl]))
    await waitFor(() => expect(handInBtn.disabled).toBe(false), { timeout: 15_000 })
    expect(bridge!.calls.filter((c) => c.verb && mutVerbs.has(c.verb))).toHaveLength(mutBefore)

    // Hold campaign-handed-in briefly to verify rapid double click sends only one call
    let release!: () => void
    bridge!.setBotHook((verb, args) => {
      if (verb !== 'campaign-handed-in') return null
      return new Promise((resolve) => {
        release = () => {
          void askBot(bridge!.homes, 'campaign-handed-in', args).then((real) => resolve(real.json))
        }
      })
    })

    fireEvent.click(handInBtn)
    fireEvent.click(handInBtn)
    await waitFor(() => {
      expect(bridge!.calls.filter((c) => c.verb === 'campaign-handed-in')).toHaveLength(1)
    })

    release()
    await waitFor(() => {
      expect(screen.queryByRole('button', { name: 'I handed it in' })).toBeNull()
      expect(screen.queryByText('Hand-In Real Campaign')).toBeNull()
    }, { timeout: 15_000 })

    const handInCalls = bridge!.calls.filter((c) => c.verb === 'campaign-handed-in')
    expect(handInCalls).toHaveLength(1)
    expect(handInCalls[0].args).toEqual(['--id', clipId])
  })

  it('UX613: I handed it in succeeds against the real bundled bot even after the pasted campaign has ended', async () => {
    const user = userEvent.setup()
    const { clipId } = await seedPostedPastedClip(bridge!.homes, {
      source: 'tryshoot',
      campaignUrl: 'https://tryshoot.com/campaigns/ended-handin',
      title: 'Ended Pasted Campaign',
      clipId: 'clip-ended-1',
      postUrl: 'https://youtube.com/shorts/ended-post-1',
      endCampaign: true
    })

    render(<ReadyHost />)

    const handInBtn = await screen.findByRole('button', { name: 'I handed it in' }, { timeout: 15_000 })
    await user.click(handInBtn)

    await waitFor(() => {
      expect(screen.queryByRole('button', { name: 'I handed it in' })).toBeNull()
      expect(screen.queryByText('Ended Pasted Campaign')).toBeNull()
    }, { timeout: 15_000 })

    const calls = bridge!.calls.filter((c) => c.verb === 'campaign-handed-in')
    expect(calls).toHaveLength(1)
    expect(calls[0].args).toEqual(['--id', clipId])
  })

  it('UX613: refusal on I handed it in keeps the card open and shows the exact bot error', async () => {
    const user = userEvent.setup()
    const list: ReviewList = {
      clips: [makeClip({ id: 'clip-refused', campaign: 'Refused Hand-In Campaign' })],
      count: 0
    }
    bridge!.setBotHook((verb) => {
      if (verb === 'review-list') return { ok: true, ...list }
      if (verb === 'campaign-handed-in') {
        return { ok: false, code: 'bad_state', error: 'Record a public post for a pasted campaign first.' }
      }
      return null
    })

    render(<ReadyHost />)

    const handInBtn = await screen.findByRole('button', { name: 'I handed it in' })
    await user.click(handInBtn)

    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toBe('Record a public post for a pasted campaign first.')
    expect(screen.getByText('Refused Hand-In Campaign')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'I handed it in' })).toBeTruthy()
  })

  it('UX613: Copy post link, Open campaign, and I handed it in never appear unless posted AND hand_in_required AND not handed_in', async () => {
    const nonQualifying: ReviewClip[] = [
      makeClip({ id: 'c-waiting', state: 'waiting', hand_in_required: true, handed_in: false, campaign: 'Waiting Clip' }),
      makeClip({ id: 'c-approved', state: 'approved', hand_in_required: true, handed_in: false, campaign: 'Approved Clip' }),
      makeClip({ id: 'c-posting', state: 'posting', hand_in_required: true, handed_in: false, campaign: 'Posting Clip' }),
      makeClip({ id: 'c-skipped', state: 'skipped', hand_in_required: true, handed_in: false, campaign: 'Skipped Clip' }),
      makeClip({ id: 'c-expired', state: 'expired', hand_in_required: true, handed_in: false, campaign: 'Expired Clip' }),
      makeClip({ id: 'c-not-req', state: 'posted', hand_in_required: false, handed_in: false, campaign: 'No Hand-In Needed' }),
      makeClip({ id: 'c-undef-req', state: 'posted', hand_in_required: undefined, handed_in: false, campaign: 'Missing Flag Clip' }),
      makeClip({ id: 'c-already-in', state: 'posted', hand_in_required: true, handed_in: true, campaign: 'Already Handed In' }),
      makeClip({
        id: 'c-other-market',
        state: 'posted',
        marketplace: 'clipster',
        manual: false,
        hand_in_required: false,
        handed_in: false,
        campaign: 'Clipster Posted Clip'
      })
    ]

    bridge!.setBotHook((verb) => (verb === 'review-list' ? { ok: true, clips: nonQualifying, count: 1 } : null))

    render(<ReadyHost />)
    await screen.findByText('Waiting Clip')

    expect(screen.queryByRole('button', { name: 'Copy post link' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Open campaign' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'I handed it in' })).toBeNull()
  })

  it('UX613 UX615: posting and recording a public post link for a pasted clip leave hand-in to the owner, actions are keyboard-operable, and review CSS wraps cleanly', async () => {
    const user = userEvent.setup()
    bridge!.installClipboardSpy()

    {
      const clips: ReviewClip[] = [
        makeClip({
          id: 'c-auto-wait',
          state: 'waiting',
          manual: false,
          recorded: false,
          hand_in_required: false,
          post_url: null,
          campaign: 'Pasted Auto Wait'
        }),
        makeClip({
          id: 'c-manual-wait',
          state: 'waiting',
          manual: true,
          recorded: false,
          hand_in_required: false,
          post_url: null,
          upload_url: 'https://studio.youtube.com',
          campaign: 'Pasted Manual Wait'
        })
      ]

      bridge!.setBotHook((verb) => {
        if (verb === 'review-list') return { ok: true, clips, count: 2 }
        if (verb === 'review-manual-record') return { ok: true, state: 'posted' }
        return null
      })

      render(<ReadyHost />)
      await screen.findByText('Pasted Auto Wait')

      expect(screen.getByRole('button', { name: 'Post clip' })).toBeTruthy()
      expect(screen.queryByRole('button', { name: 'Post and hand in' })).toBeNull()

      expect(screen.queryByRole('button', { name: 'Hand it in' })).toBeNull()
      const addLinkBtn = screen.getByRole('button', { name: 'Add post link' })
      addLinkBtn.focus()
      await user.keyboard('{Enter}')

      const urlInput = await screen.findByLabelText('Public post link')
      fireEvent.change(urlInput, { target: { value: 'https://youtube.com/shorts/manual-pub-1' } })

      const saveLinkBtn = screen.getByRole('button', { name: 'Save post link' })
      trustNextEvent = true
      try {
        fireEvent.click(saveLinkBtn)
      } finally {
        trustNextEvent = false
      }

      await waitFor(() => {
        expect(bridge!.calls.filter((c) => c.verb === 'review-manual-record')).toHaveLength(1)
      })
      expect(bridge!.openedUrls).toHaveLength(0)
      expect(bridge!.copiedTexts).toHaveLength(0)
      expect(bridge!.calls.filter((c) => c.verb === 'campaign-handed-in')).toHaveLength(0)

      const css = readFileSync(resolve(__dirname, '../src/components/ready-for-you.css'), 'utf8')
      expect(css).toMatch(/\.review-actions\s*\{[^}]*flex-wrap:\s*wrap/)
    }
  })
})
