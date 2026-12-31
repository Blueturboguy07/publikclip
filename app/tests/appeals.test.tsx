// @vitest-environment jsdom
/**
 * Appeals screen, store, Home "Needs you", and Clips integration tests.
 * Uses the real api.ts bot wrapper, real bridge.ts, real useAppeals store,
 * real desk/appeals.ts transforms, and real React components; only the
 * Tauri IPC process boundary (@tauri-apps/api/core invoke) and desk read
 * boundary are replaced.
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const invokeMock = vi.fn<(cmd: string, args?: Record<string, unknown>) => Promise<unknown>>()
const readDeskMock = vi.fn<() => Promise<unknown>>()
const openLinkMock = vi.fn<(url: string) => void>()

vi.mock('@tauri-apps/api/core', () => ({
  isTauri: () => true,
  invoke: (cmd: string, args?: Record<string, unknown>) => invokeMock(cmd, args)
}))
vi.mock('@tauri-apps/api/event', () => ({
  listen: async () => () => {}
}))
vi.mock('../src/desk/source', () => ({
  readDesk: () => readDeskMock(),
  openLink: (url: string) => openLinkMock(url)
}))

import type { DeskFeed } from '../src/desk/useDesk'
import type { RawStatus } from '../src/desk/types'

function makeItem(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    submission_id: 'sub-1',
    cr_submission_id: 'cr-1',
    post_id: 101,
    campaign_id: 'camp-1',
    campaign_title: 'Founder Clips',
    account_id: 'yt-main',
    platform: 'youtube',
    clip_title: 'How to retain viewers in 3 seconds',
    post_url: 'https://youtube.com/shorts/xyz123',
    rejection_note: 'Views look artificial',
    category: 'views',
    rejected_at: '2026-12-25T10:00:00Z',
    deadline_at: '2027-01-24T10:00:00Z',
    deadline_passed: false,
    days_left: 28,
    org_verified: false,
    case_id: null,
    state: 'needs_review',
    verdict: 'strong',
    reasons: ['Studio traffic sources show 86% YouTube Shorts feed views.'],
    risks: [],
    missing: [],
    next_time: '',
    draft: 'All views came organically from the YouTube Shorts feed as shown in the attached Studio PDF.',
    draft_max_chars: 500,
    files: [
      {
        path: '/tmp/autoclip/appeals/sub-1/studio.pdf',
        name: 'studio.pdf',
        kind: 'pdf',
        size_bytes: 42000,
        exists: true
      }
    ],
    send_attempted_at: null,
    sent_at: null,
    outcome: null,
    outcome_reason: null,
    outcome_at: null,
    already_tried: false,
    can_send: true,
    can_skip: true,
    first_appeal: true,
    change: null,
    ...overrides
  }
}

function makeListPayload(items: Record<string, unknown>[], overrides: Record<string, unknown> = {}) {
  const waiting = items.filter((x) => x.state === 'needs_review' || x.state === 'ready').length
  const sent = items.filter((x) => x.state === 'sent' || x.state === 'sending' || x.state === 'send_uncertain').length
  const won = items.filter((x) => x.state === 'won').length
  const lost = items.filter((x) => x.state === 'lost').length
  const skipped = items.filter((x) => x.state === 'skipped').length
  const not_worth = items.filter((x) => x.state === 'do_not_appeal').length
  return {
    ok: true,
    settings: { mode: 'auto', about: '' },
    total: items.length,
    total_sent: sent + won + lost,
    sent_today: 0,
    max_per_day: 1,
    counts: { waiting, sent, won, lost, skipped, not_worth },
    items,
    changes: [],
    ...overrides
  }
}

function makeFeed(overrides: Partial<DeskFeed> = {}): DeskFeed {
  return {
    status: null,
    desk: {
      reportedAt: Date.now(),
      fresh: true,
      money: {
        earned: 0,
        pending: 0,
        paid: 0,
        today: 0,
        week: 0,
        month: 0,
        views: 0,
        estimated: false,
        estimatedViews: 0
      },
      views: { total: 0, estimated: 0 },
      lanes: [],
      needs: [],
      problems: [],
      resting: [],
      campaigns: [],
      posts: [],
      needsKnown: true
    } as unknown as DeskFeed['desk'],
    phase: 'ready',
    source: 'local',
    reading: false,
    problem: null,
    errorCode: null,
    now: Date.parse('2026-12-27T12:00:00Z'),
    read: vi.fn(),
    ...overrides
  }
}

async function loadModules() {
  vi.resetModules()
  const [{ default: Appeals }, { default: Home }, useAppealsMod, appealsDeskMod] = await Promise.all([
    import('../src/components/Appeals'),
    import('../src/components/Home'),
    import('../src/accounts/useAppeals'),
    import('../src/desk/appeals')
  ])
  return { Appeals, Home, useAppealsMod, appealsDeskMod }
}

beforeEach(() => {
  invokeMock.mockReset()
  readDeskMock.mockReset()
  openLinkMock.mockReset()
  localStorage.clear()
  if (typeof globalThis.ResizeObserver === 'undefined') {
    globalThis.ResizeObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver
  }
  if (typeof HTMLDialogElement !== 'undefined') {
    HTMLDialogElement.prototype.showModal = function () {
      this.setAttribute('open', '')
      ;(this as unknown as { open: boolean }).open = true
    }
    HTMLDialogElement.prototype.close = function () {
      this.removeAttribute('open')
      ;(this as unknown as { open: boolean }).open = false
      this.dispatchEvent(new Event('close'))
    }
  }
})

afterEach(() => {
  cleanup()
})

describe('Appeals screen core states (Brief items 2 and 4)', () => {
  it('shows loading state before the first bridge response arrives without flashing empty', async () => {
    let resolveList!: (v: unknown) => void
    invokeMock.mockImplementation((cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return new Promise((r) => {
          resolveList = r
        })
      }
      return Promise.resolve({ ok: true })
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)

    expect(await screen.findByText(/Reading appeals/i)).toBeTruthy()
    expect(screen.queryByText(/No rejected clips yet/i)).toBeNull()

    await act(async () => {
      resolveList(makeListPayload([]))
    })
    expect(await screen.findByText(/No rejected clips yet/i)).toBeTruthy()
  })

  it('shows plain empty state when there are zero rejected clips', async () => {
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') return makeListPayload([])
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)

    expect(await screen.findByText(/No rejected clips yet/i)).toBeTruthy()
    expect(screen.queryByRole('button', { name: /Send appeal/i })).toBeNull()
  })

  it('shows error alert with Retry button when bridge returns an error', async () => {
    let attempt = 0
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        attempt += 1
        if (attempt === 1) {
          return { ok: false, code: 'db_locked', error: 'The bot database is locked.' }
        }
        return makeListPayload([makeItem()])
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)

    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toContain('The bot database is locked.')

    const user = userEvent.setup()
    await user.click(within(alert).getByRole('button', { name: /Try again/i }))

    expect(await screen.findByText('How to retain viewers in 3 seconds')).toBeTruthy()
    expect(attempt).toBe(2)
  })

  it('handles offline local bridge by falling back to remote status read-only and blocking send', async () => {
    invokeMock.mockRejectedValue(new Error('Bot process offline'))

    const remoteStatus = {
      appeals: {
        mode: 'auto',
        pending_review: [
          {
            submission_id: 'sub-remote-1',
            campaign_id: 'camp-1',
            account_id: 'yt-main',
            platform: 'youtube',
            state: 'needs_review',
            verdict: 'strong',
            deadline_at: '2027-01-20T00:00:00Z',
            rejected_at: '2026-12-21T00:00:00Z',
            clip_title: 'Offline remote clip',
            rejection_note: 'Low engagement',
            draft: 'Remote draft text.'
          }
        ],
        recent: [],
        changes: []
      }
    } as unknown as RawStatus

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed({ status: remoteStatus, source: 'published' })} go={vi.fn()} find={null} />)

    expect(await screen.findByText('Offline remote clip')).toBeTruthy()
    const user = userEvent.setup()
    await user.click(screen.getByText('Offline remote clip'))

    expect(await screen.findByText(/Read-only here\. Open PublikClip on the bot computer to act\./i)).toBeTruthy() // UX70
    expect(screen.queryByRole('button', { name: /Send appeal/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /Do not appeal/i })).toBeNull()
  })

  it('renders long German and Japanese titles cleanly with reachable Send and Skip controls', async () => {
    const germanTitle =
      'Donaudampfschifffahrtselektrizitaetenhauptbetriebswerkbauunterbeamtengesellschaft Kurzclip'
    const jpTitle =
      '日本語のとても長いクリップタイトルでスペースが一切ない場合の表示崩れ確認テスト用文字列九十九文字以上続く長いタイトルの描画検証'

    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([
          makeItem({ submission_id: 'sub-de', clip_title: germanTitle }),
          makeItem({ submission_id: 'sub-jp', clip_title: jpTitle })
        ])
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)

    expect(await screen.findByText(germanTitle)).toBeTruthy()
    expect(screen.getByText(jpTitle)).toBeTruthy()

    const user = userEvent.setup()
    await user.click(screen.getByText(jpTitle))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(jpTitle)).toBeTruthy()
    expect(within(dialog).getByRole('button', { name: /Send appeal/i })).toBeTruthy()
    expect(within(dialog).getByRole('button', { name: /Do not appeal/i })).toBeTruthy()
  })

  it('handles 0 files and 5 files (including opening existing files and disabling missing ones)', async () => {
    const fiveFiles = [
      { path: '/tmp/a/appeals/sub-5/studio.pdf', name: 'studio.pdf', kind: 'pdf', size_bytes: 102400, exists: true },
      { path: '/tmp/a/appeals/sub-5/rec.mp4', name: 'rec.mp4', kind: 'video', size_bytes: 12 * 1024 * 1024, exists: true },
      { path: '/tmp/a/appeals/sub-5/p1.png', name: 'p1.png', kind: 'picture', size_bytes: 51200, exists: true },
      { path: '/tmp/a/appeals/sub-5/p2.png', name: 'p2.png', kind: 'picture', size_bytes: 61440, exists: true },
      { path: '/tmp/a/appeals/sub-5/p3.png', name: 'p3.png', kind: 'picture', size_bytes: 0, exists: false }
    ]

    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([
          makeItem({ submission_id: 'sub-0', clip_title: 'Zero Files Clip', files: [] }),
          makeItem({ submission_id: 'sub-5', clip_title: 'Five Files Clip', files: fiveFiles })
        ])
      }
      if (cmd === 'appeal_open_file') {
        return { ok: true }
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)

    const user = userEvent.setup()
    // 0 files
    await user.click(await screen.findByText('Zero Files Clip'))
    const dlg0 = await screen.findByRole('dialog')
    expect(within(dlg0).queryByText(/Files attached/i)).toBeNull()
    expect(within(dlg0).getByText('No attachments.')).toBeTruthy()
    await user.click(within(dlg0).getByRole('button', { name: /Close/i }))

    // 5 files
    await user.click(screen.getByText('Five Files Clip'))
    const dlg5 = await screen.findByRole('dialog')
    expect(within(dlg5).getByText(/Files attached \(5\)/i)).toBeTruthy()
    const fileButtons = within(dlg5).getAllByRole('button', { name: /Studio PDF|Screen recording|Screenshot/i })
    expect(fileButtons).toHaveLength(5)
    expect((fileButtons[4] as HTMLButtonElement).disabled).toBe(true)

    await user.click(fileButtons[0])
    expect(invokeMock).toHaveBeenCalledWith('appeal_open_file', {
      path: '/tmp/a/appeals/sub-5/studio.pdf'
    })
  })

  it('blocks sending when deadline has passed and allows sending when deadline is today', async () => {
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([
          makeItem({
            submission_id: 'sub-expired',
            clip_title: 'Expired Clip',
            state: 'needs_review',
            deadline_at: '2026-12-26T00:00:00Z',
            deadline_passed: true,
            days_left: 0,
            can_send: false
          }),
          makeItem({
            submission_id: 'sub-today',
            clip_title: 'Due Today Clip',
            state: 'needs_review',
            deadline_at: '2026-12-27T20:00:00Z',
            deadline_passed: false,
            days_left: 1,
            can_send: true
          })
        ])
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)

    const user = userEvent.setup()
    // Expired item
    await user.click(await screen.findByText('Expired Clip'))
    const expDlg = await screen.findByRole('dialog')
    expect(within(expDlg).getByText(/The appeal deadline has passed/i)).toBeTruthy()
    expect(within(expDlg).queryByRole('button', { name: /Send appeal/i })).toBeNull()
    await user.click(within(expDlg).getByRole('button', { name: /Close/i }))

    // Due today item
    await user.click(screen.getByText('Due Today Clip'))
    const todayDlg = await screen.findByRole('dialog')
    expect(within(todayDlg).getByText(/Last day/)).toBeTruthy()
    expect(within(todayDlg).queryByText(/1 day left/i)).toBeNull()
    expect(within(todayDlg).getByRole('button', { name: /Send appeal/i })).toBeTruthy()
  })
})

describe('Single-appeal-per-clip, first appeal gate, evidence honesty, and settings', () => {
  it('shows first appeal ever in auto mode on Home Needs you and opens Appeals in one click', async () => {
    const firstItem = makeItem({
      submission_id: 'sub-first',
      clip_title: 'First Rejected Clip',
      first_appeal: true,
      state: 'needs_review'
    })
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([firstItem], { settings: { mode: 'auto', about: '' }, total_sent: 0 })
      }
      if (cmd === 'bot_app' && args?.verb === 'status') {
        return {
          ok: true,
          bot: { installed: true, running: true, pid: 100, posting_on: true },
          llm: 'gemini',
          accounts: [
            {
              id: 'yt-main',
              platform: 'youtube',
              handle: '@creator',
              state: 'connected',
              state_why: null,
              active: true,
              posting: true,
              posts_today: 1,
              daily_cap: 3,
              views: 5000,
              next_slot_at: null,
              last_checked_at: null
            }
          ]
        }
      }
      return { ok: true }
    })

    const go = vi.fn()
    const { Home } = await loadModules()
    render(<Home feed={makeFeed()} go={go} canEdit={() => false} onEdit={vi.fn()} />)

    const needsBtn = await screen.findByRole('button', { name: /First Rejected Clip/i })
    expect(needsBtn.textContent).toContain('waiting for your approval to send')

    const user = userEvent.setup()
    await user.click(needsBtn)
    expect(go).toHaveBeenCalledWith('appeals', 'sub-first')
  })

  it('sends an appeal once with confirmation, updates to sent, and locks out any second send', async () => {
    let sent = false
    const pendingItem = makeItem({ submission_id: 'sub-send-1', clip_title: 'Send Once Clip' })
    const sentItem = makeItem({
      submission_id: 'sub-send-1',
      clip_title: 'Send Once Clip',
      state: 'sent',
      already_tried: true,
      can_send: false,
      can_skip: false,
      send_attempted_at: '2026-12-27T12:00:00Z',
      sent_at: '2026-12-27T12:00:05Z'
    })

    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([sent ? sentItem : pendingItem])
      }
      if (cmd === 'bot_app' && args?.verb === 'appeal-send') {
        sent = true
        return { ok: true, state: 'sent', appeal: sentItem }
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find="sub-send-1" />)

    const dialog = await screen.findByRole('dialog')
    const user = userEvent.setup()
    await user.click(within(dialog).getByRole('button', { name: /Send appeal/i }))

    const confirm = await screen.findByRole('alertdialog')
    expect(confirm.textContent).toContain('You can appeal a clip only once')
    await user.click(within(confirm).getByRole('button', { name: /Send appeal/i }))

    await waitFor(() => {
      expect(screen.queryByRole('alertdialog')).toBeNull()
    })

    const sendCalls = invokeMock.mock.calls.filter(
      ([cmd, args]) => cmd === 'bot_app' && args?.verb === 'appeal-send'
    )
    expect(sendCalls).toHaveLength(1)
    expect(sendCalls[0][1]).toEqual({ verb: 'appeal-send', args: ['--id', 'sub-send-1'] })
    expect(await within(dialog).findByText(/Appeals can only be sent once\./i)).toBeTruthy() // UX70
    expect(within(dialog).queryByRole('button', { name: /Send appeal/i })).toBeNull()
  })

  it('locks send_uncertain (mid-send crash) so a second send button never renders', async () => {
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([
          makeItem({
            submission_id: 'sub-crash',
            clip_title: 'Crashed Mid Send',
            state: 'send_uncertain',
            already_tried: true,
            can_send: false,
            can_skip: false,
            send_attempted_at: '2026-12-27T11:55:00Z'
          })
        ])
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find="sub-crash" />)

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getAllByText(/Tried to send \(check status\)/i).length).toBeGreaterThan(0)
    expect(within(dialog).getByText(/Appeals can only be sent once\./i)).toBeTruthy() // UX70
    expect(within(dialog).queryByRole('button', { name: /Send appeal/i })).toBeNull()
    expect(within(dialog).queryByRole('button', { name: /Do not appeal/i })).toBeNull()
  })

  it('locks UI immediately if a second window tries to send an already-sent appeal', async () => {
    const staleItem = makeItem({ submission_id: 'sub-2win', clip_title: 'Two Window Clip' })
    const alreadySentItem = makeItem({
      submission_id: 'sub-2win',
      clip_title: 'Two Window Clip',
      state: 'sent',
      already_tried: true,
      can_send: false,
      can_skip: false,
      send_attempted_at: '2026-12-27T12:00:00Z',
      sent_at: '2026-12-27T12:00:02Z'
    })

    let firstLoad = true
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        const out = makeListPayload([firstLoad ? staleItem : alreadySentItem])
        firstLoad = false
        return out
      }
      if (cmd === 'bot_app' && args?.verb === 'appeal-send') {
        return {
          ok: false,
          code: 'already_sent',
          error: 'This appeal was already sent or tried (state: sent).',
          appeal: alreadySentItem
        }
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find="sub-2win" />)

    const dialog = await screen.findByRole('dialog')
    const user = userEvent.setup()
    await user.click(within(dialog).getByRole('button', { name: /Send appeal/i }))
    const confirm = await screen.findByRole('alertdialog')
    await user.click(within(confirm).getByRole('button', { name: /Send appeal/i }))

    expect(await within(dialog).findByText(/already sent or tried/i)).toBeTruthy()
    expect(within(dialog).queryByRole('button', { name: /Send appeal/i })).toBeNull()
  })

  it('skips an appeal and removes Send and Skip buttons', async () => {
    let skipped = false
    const pending = makeItem({ submission_id: 'sub-skip', clip_title: 'Skip Me Clip' })
    const afterSkip = makeItem({
      submission_id: 'sub-skip',
      clip_title: 'Skip Me Clip',
      state: 'skipped',
      can_send: false,
      can_skip: false
    })

    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([skipped ? afterSkip : pending])
      }
      if (cmd === 'bot_app' && args?.verb === 'appeal-skip') {
        skipped = true
        return { ok: true, state: 'skipped', appeal: afterSkip }
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find="sub-skip" />)

    const dialog = await screen.findByRole('dialog')
    const user = userEvent.setup()
    await user.click(within(dialog).getByRole('button', { name: /Do not appeal/i }))

    expect((await within(dialog).findAllByText(/Marked as do not appeal/i)).length).toBeGreaterThan(0)
    expect(within(dialog).queryByRole('button', { name: /Send appeal/i })).toBeNull()
  })

  it('never claims views are proven real when Studio evidence was not read', async () => {
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([
          makeItem({
            submission_id: 'sub-no-ev',
            clip_title: 'Unread Analytics Clip',
            verdict: 'weak',
            reasons: ['Missing Studio analytics; cannot verify traffic sources.'],
            missing: ['Missing Studio analytics; cannot verify traffic sources.'],
            draft: 'Requesting manual review of this clip.'
          })
        ])
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find="sub-no-ev" />)

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getAllByText(/Missing Studio analytics/i).length).toBeGreaterThanOrEqual(1)
    const bodyText = dialog.textContent?.toLowerCase() ?? ''
    expect(bodyText).not.toContain('proven real')
    expect(bodyText).not.toContain('proven organic')
  })

  it('saves mode and about line through appeals-settings-set', async () => {
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([])
      }
      if (cmd === 'bot_app' && args?.verb === 'appeals-settings-set') {
        return { ok: true, settings: { mode: 'ask', about: 'Daily founder podcast clips' } }
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)

    await screen.findByText(/No rejected clips yet/i)
    const user = userEvent.setup()
    await user.click(screen.getByRole('tab', { name: /Settings/i }))
    await user.click(screen.getByRole('radio', { name: /Ask me first/i }))
    expect(invokeMock).toHaveBeenCalledWith('bot_app', {
      verb: 'appeals-settings-set',
      args: ['--mode', 'ask']
    })
    const input = screen.getByLabelText(/One line about yourself/i)
    await user.clear(input)
    await user.type(input, 'Daily founder podcast clips')
    await user.click(screen.getByRole('button', { name: /Save/i }))

    expect(await screen.findByText(/Saved/i)).toBeTruthy()
    expect(invokeMock).toHaveBeenCalledWith('bot_app', {
      verb: 'appeals-settings-set',
      args: ['--about', 'Daily founder podcast clips']
    })
  })
})

describe('Converted fault reproducers (UI-1 to UI-6) as normal tests', () => {
  it('Fault UI-1: detail sheet must show 500-char real-site limit and warn when draft exceeds 500 chars', async () => {
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([makeItem({ submission_id: 'sub-501', draft: 'X'.repeat(650) })])
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find="sub-501" />)
    const dialog = await screen.findByRole('dialog')
    expect(dialog.textContent).toContain('500')
    expect(dialog.textContent).not.toContain('1,200')
  })

  it('Fault UI-2: detail sheet must show why an appeal makes sense (verdict / positive reasons) for needs_review', async () => {
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([
          makeItem({
            submission_id: 'sub-why',
            state: 'needs_review',
            verdict: 'strong',
            reasons: ['Studio traffic sources show 86% YouTube Shorts feed views.'],
            missing: []
          })
        ])
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find="sub-why" />)
    const dialog = await screen.findByRole('dialog')
    expect(dialog.textContent).toContain('86% YouTube Shorts feed views')
  })

  it('Fault UI-3: synchronous double-click / double sendAppeal must invoke appeal-send at most once', async () => {
    const resolvers: Array<(v: unknown) => void> = []
    invokeMock.mockImplementation((cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return Promise.resolve(makeListPayload([makeItem({ submission_id: 'sub-dbl' })]))
      }
      if (cmd === 'bot_app' && args?.verb === 'appeal-send') {
        return new Promise((r) => {
          resolvers.push(r)
        })
      }
      return Promise.resolve({ ok: true })
    })

    const { useAppealsMod } = await loadModules()
    await useAppealsMod.refreshAppeals()

    const p1 = useAppealsMod.sendAppeal('sub-dbl')
    const p2 = useAppealsMod.sendAppeal('sub-dbl')

    const sendCalls = invokeMock.mock.calls.filter(
      ([cmd, args]) => cmd === 'bot_app' && args?.verb === 'appeal-send'
    )
    const sentReply = { ok: true, state: 'sent', appeal: makeItem({ submission_id: 'sub-dbl', state: 'sent', already_tried: true, can_send: false }) }
    for (const r of resolvers) r(sentReply)
    await Promise.all([p1, p2])

    expect(sendCalls).toHaveLength(1)
  })

  it('Fault UI-4: failed load with no data must not also claim "No rejected clips yet"', async () => {
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return { ok: false, code: 'bot_broken', error: 'Bot is offline.' }
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)
    await screen.findByRole('alert')
    expect(screen.queryByText(/No rejected clips yet/i)).toBeNull()
  })

  it('Fault UI-5: appealFileLabel must map bot kinds studio_pdf, screen_recording, screenshot', async () => {
    const { appealsDeskMod } = await loadModules()
    expect(
      appealsDeskMod.appealFileLabel(
        { path: '/tmp/a/f1.pdf', name: 'f1.pdf', kind: 'studio_pdf', size_bytes: 100, exists: true },
        0
      )
    ).toBe('Studio PDF')
    expect(
      appealsDeskMod.appealFileLabel(
        { path: '/tmp/a/f2.mp4', name: 'f2.mp4', kind: 'screen_recording', size_bytes: 100, exists: true },
        1
      )
    ).toBe('Screen recording')
    expect(
      appealsDeskMod.appealFileLabel(
        { path: '/tmp/a/f3.png', name: 'f3.png', kind: 'screenshot', size_bytes: 100, exists: true },
        2
      )
    ).toBe('Screenshot 3')
  })

  it('Fault UI-6: settings placeholder must not encourage claiming edits were made by hand (AP6)', async () => {
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') return makeListPayload([])
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)
    await screen.findByText(/No rejected clips yet/i)
    const user = userEvent.setup()
    await user.click(screen.getByRole('tab', { name: /Settings/i }))
    const input = screen.getByLabelText(/One line about yourself/i) as HTMLInputElement
    expect(input.placeholder.length).toBeGreaterThan(0)
    expect(input.placeholder.toLowerCase()).not.toContain('by hand')
  })
})


describe('New appeals behaviors (500 UTF-16 emoji/newlines, mode off, oversized/6th file, long titles, last day, failed refresh)', () => {
  it('allows exact 500 UTF-16 chars with emoji and line breaks and blocks 501 UTF-16 chars via emoji', async () => {
    // 492 + 2 (fire emoji) + 1 (newline) + 2 (clapper) + 1 (newline) + 2 ("ok") = 500 UTF-16 units
    const exact500 = `${'a'.repeat(492)}🔥\n🎬\nok`
    expect(exact500.length).toBe(500)
    // 499 + 2 (fire emoji) = 501 UTF-16 units
    const over501 = `${'a'.repeat(499)}🔥`
    expect(over501.length).toBe(501)

    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([
          makeItem({ submission_id: 'sub-500', clip_title: 'Exact 500 Clip', draft: exact500, draft_len: 500, draft_max_chars: 500, can_send: true }),
          makeItem({
            submission_id: 'sub-501-e',
            clip_title: 'Emoji 501 Clip',
            draft: over501,
            draft_len: 501,
            draft_max_chars: 500,
            send_block_reason: 'The draft is longer than 500 characters.',
            can_send: false
          })
        ])
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)
    const user = userEvent.setup()

    await user.click(await screen.findByText('Exact 500 Clip'))
    const dlg500 = await screen.findByRole('dialog')
    expect(dlg500.textContent).toContain('500 / 500 characters')
    expect(within(dlg500).getByRole('button', { name: /Send appeal/i })).toBeTruthy()
    await user.click(within(dlg500).getByRole('button', { name: /Close/i }))

    await user.click(screen.getByText('Emoji 501 Clip'))
    const dlg501 = await screen.findByRole('dialog')
    expect(dlg501.textContent).toContain('501 / 500 characters')
    expect(dlg501.textContent).toContain('The draft is longer than 500 characters.')
    expect(within(dlg501).queryByRole('button', { name: /Send appeal/i })).toBeNull()
  })

  it('exposes Automatic, Ask me first, and Off modes and blocks sending when mode is Off', async () => {
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload(
          [
            makeItem({
              submission_id: 'sub-off',
              clip_title: 'Paused Clip',
              send_block_reason: 'Appeals are turned off.',
              can_send: false
            })
          ],
          { settings: { mode: 'off', about: '' } }
        )
      }
      if (cmd === 'bot_app' && args?.verb === 'appeals-settings-set') {
        return { ok: true, settings: { mode: 'off', about: '' } }
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)
    const user = userEvent.setup()

    await user.click(await screen.findByText('Paused Clip'))
    const dlg = await screen.findByRole('dialog')
    expect(dlg.textContent).toContain('Appeals are turned off.')
    expect(within(dlg).queryByRole('button', { name: /Send appeal/i })).toBeNull()
    await user.click(within(dlg).getByRole('button', { name: /Close/i }))

    await user.click(screen.getByRole('tab', { name: /Settings/i }))
    const radios = screen.getAllByRole('radio')
    expect(radios).toHaveLength(3)
    expect(screen.getByRole('radio', { name: /Automatic/i })).toBeTruthy()
    expect(screen.getByRole('radio', { name: /Ask me first/i })).toBeTruthy()
    const offRadio = screen.getByRole('radio', { name: /Off/i }) as HTMLInputElement
    expect(offRadio.checked).toBe(true)

    await user.click(screen.getByRole('radio', { name: /Ask me first/i }))
    expect(invokeMock).toHaveBeenCalledWith('bot_app', {
      verb: 'appeals-settings-set',
      args: ['--mode', 'ask']
    })
  })

  it('blocks send and displays file_problem once for an oversized file and a sixth file', async () => {
    const fiveFiles = Array.from({ length: 5 }, (_, i) => ({
      path: `/tmp/a/appeals/sub-6/shot${i + 1}.png`,
      name: `shot${i + 1}.png`,
      kind: 'screenshot',
      size_bytes: 1024,
      exists: true
    }))

    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([
          makeItem({
            submission_id: 'sub-big',
            clip_title: 'Oversized File Clip',
            files: [],
            file_problem: 'huge.pdf is over the 10 MB limit.',
            send_block_reason: 'huge.pdf is over the 10 MB limit.',
            can_send: false
          }),
          makeItem({
            submission_id: 'sub-6',
            clip_title: 'Six Files Clip',
            files: fiveFiles,
            file_problem: 'An appeal can have up to 5 attachments.',
            send_block_reason: 'An appeal can have up to 5 attachments.',
            can_send: false
          })
        ])
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)
    const user = userEvent.setup()

    await user.click(await screen.findByText('Oversized File Clip'))
    const dlgBig = await screen.findByRole('dialog')
    expect(within(dlgBig).getAllByText('huge.pdf is over the 10 MB limit.')).toHaveLength(1)
    expect(within(dlgBig).queryByRole('button', { name: /Send appeal/i })).toBeNull()
    await user.click(within(dlgBig).getByRole('button', { name: /Close/i }))

    await user.click(screen.getByText('Six Files Clip'))
    const dlgSix = await screen.findByRole('dialog')
    expect(within(dlgSix).getAllByText('An appeal can have up to 5 attachments.')).toHaveLength(1)
    expect(within(dlgSix).getByText('Files attached (5)')).toBeTruthy()
    expect(within(dlgSix).queryByRole('button', { name: /Send appeal/i })).toBeNull()
  })

  it('keeps older data visible with a truthful status note when a subsequent refresh fails', async () => {
    let calls = 0
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        calls += 1
        if (calls === 1) {
          return makeListPayload([makeItem({ submission_id: 'sub-keep', clip_title: 'Existing Loaded Clip' })])
        }
        return { ok: false, code: 'db_locked', error: 'Database temporarily busy.' }
      }
      return { ok: true }
    })

    const { Appeals, useAppealsMod } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)

    expect(await screen.findByText('Existing Loaded Clip')).toBeTruthy()

    await act(async () => {
      await useAppealsMod.refreshAppeals()
    })

    expect(screen.getByText('Existing Loaded Clip')).toBeTruthy()
    expect(screen.getByText(/Could not refresh\. Showing the last available appeals\./i)).toBeTruthy()
    expect(screen.queryByText(/No rejected clips yet/i)).toBeNull()
  })

  it('guards concurrent sendAppeal calls across submission_id and cr_submission_id aliases', async () => {
    const resolvers: Array<(v: unknown) => void> = []
    invokeMock.mockImplementation((cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return Promise.resolve(makeListPayload([makeItem({ submission_id: 'sub-alias', cr_submission_id: 'cr-alias' })]))
      }
      if (cmd === 'bot_app' && args?.verb === 'appeal-send') {
        return new Promise((r) => {
          resolvers.push(r)
        })
      }
      return Promise.resolve({ ok: true })
    })

    const { useAppealsMod } = await loadModules()
    await useAppealsMod.refreshAppeals()

    const p1 = useAppealsMod.sendAppeal('sub-alias')
    const p2 = useAppealsMod.sendAppeal('cr-alias')

    const sendCalls = invokeMock.mock.calls.filter(
      ([cmd, args]) => cmd === 'bot_app' && args?.verb === 'appeal-send'
    )
    expect(sendCalls).toHaveLength(1)

    const sentReply = {
      ok: true,
      state: 'sent',
      appeal: makeItem({ submission_id: 'sub-alias', cr_submission_id: 'cr-alias', state: 'sent', already_tried: true, can_send: false })
    }
    for (const r of resolvers) r(sentReply)
    const [r1, r2] = await Promise.all([p1, p2])
    expect(r1.ok).toBe(true)
    expect(r2.ok).toBe(false)
    expect(r2.code).toBe('send_in_progress')
  })

  it('handles unbroken 220-char titles and renders Last day vs 2 days left vs Deadline passed', async () => {
    const longUnbroken = `Unbroken_${'Z'.repeat(210)}_End`
    invokeMock.mockImplementation(async (cmd, args) => {
      if (cmd === 'bot_app' && args?.verb === 'appeals-list') {
        return makeListPayload([
          makeItem({ submission_id: 'sub-long', clip_title: longUnbroken, days_left: 1, deadline_passed: false, can_send: true }),
          makeItem({ submission_id: 'sub-2d', clip_title: 'Two Days Clip', days_left: 2, deadline_passed: false, can_send: true }),
          makeItem({ submission_id: 'sub-exp', clip_title: 'Past Deadline Clip', days_left: 0, deadline_passed: true, can_send: false })
        ])
      }
      return { ok: true }
    })

    const { Appeals } = await loadModules()
    render(<Appeals feed={makeFeed()} go={vi.fn()} find={null} />)
    const user = userEvent.setup()

    expect(await screen.findByText(longUnbroken)).toBeTruthy()
    expect(screen.getByText(/Last day/)).toBeTruthy()
    expect(screen.getByText(/2 days left/)).toBeTruthy()
    expect(screen.getByText(/Deadline passed/)).toBeTruthy()
    expect(screen.queryByText(/1 day left/i)).toBeNull()

    await user.click(screen.getByText(longUnbroken))
    const dlg = await screen.findByRole('dialog')
    expect(within(dlg).getByText(longUnbroken)).toBeTruthy()
    expect(within(dlg).getByRole('button', { name: /Send appeal/i })).toBeTruthy()
    expect(within(dlg).getByRole('button', { name: /Do not appeal/i })).toBeTruthy()
  })
})
