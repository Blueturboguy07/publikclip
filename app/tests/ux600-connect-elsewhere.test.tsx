// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ConnectSetup } from '../src/accounts/ConnectSetup'
import type { Account, OtherComputerAccount, OtherComputerStatusSuccess } from '../src/accounts/bridge'
import { refreshBotApp, refreshOtherComputer } from '../src/accounts/useBotApp'

const ipc = vi.hoisted(() => ({ invoke: vi.fn() }))
vi.mock('@tauri-apps/api/core', async (original) => ({
  ...await original<typeof import('@tauri-apps/api/core')>(),
  invoke: ipc.invoke,
  isTauri: () => true,
}))

let localAccounts: Account[]
let remoteStatus: OtherComputerStatusSuccess
let run: Record<string, unknown> | null
let attempts: Array<Record<string, unknown>>
let seq: number

function remoteAccount(overrides: Partial<OtherComputerAccount> & { id: string; platform: string; handle: string }): OtherComputerAccount {
  return {
    display_name: `@${overrides.handle.replace(/^@+/, '')}`,
    computer: 'Studio PC',
    state: 'connected',
    state_why: null,
    active_on_remote: true,
    posts_today: 0,
    last_post_at: null,
    views: null,
    posts_count: 0,
    url: null,
    read_only: true,
    ...overrides,
  }
}

function makeRemoteStatus(accounts: OtherComputerAccount[], computer = 'Studio PC'): OtherComputerStatusSuccess {
  return {
    ok: true,
    configured: true,
    source: { kind: 'folder', name: computer, url: null, branch: null, path: '/tmp/other-computer' },
    computer,
    status_time: '2026-12-28T12:00:00Z',
    fetched_at: '2026-12-28T12:00:00Z',
    age_minutes: 1,
    stale: false,
    offline: false,
    refreshed: true,
    refresh_error: null,
    accounts,
    posts: [],
  }
}

function unconfiguredRemote(): OtherComputerStatusSuccess {
  return {
    ok: true,
    configured: false,
    source: null,
    computer: null,
    status_time: null,
    fetched_at: null,
    age_minutes: null,
    stale: false,
    offline: false,
    refreshed: false,
    refresh_error: null,
    accounts: [],
    posts: [],
  }
}

function localActions() {
  return ipc.invoke.mock.calls.filter(([name]) => name === 'connect_local')
}

function fill(scope: ReturnType<typeof within>, label: string, value: string) {
  const field = scope.getByLabelText(label) as HTMLInputElement
  fireEvent.change(field, { target: { value } })
  return field
}

async function hydrateStore(accounts: Account[], other: OtherComputerStatusSuccess) {
  localAccounts = accounts
  remoteStatus = other
  await refreshBotApp()
  await refreshOtherComputer(true)
  ipc.invoke.mockClear()
}

beforeEach(async () => {
  localAccounts = []
  remoteStatus = unconfiguredRemote()
  run = null
  attempts = []
  seq = 0
  localStorage.clear()
  sessionStorage.clear()
  vi.stubGlobal('__TAURI_INTERNALS__', {})
  Object.defineProperty(window, '__TAURI_INTERNALS__', { configurable: true, value: {} })
  vi.spyOn(crypto, 'randomUUID').mockImplementation(() => `66666666-2345-4567-89ab-${String(++seq).padStart(12, '0')}`)
  ipc.invoke.mockReset()
  ipc.invoke.mockImplementation(async (name: string, payload: { verb?: string }) => {
    if (name === 'bot_app') {
      if (payload.verb === 'connect-run-status') return { ok: true, run, attempts: [...attempts] }
      if (payload.verb === 'status') return { ok: true, accounts: localAccounts, bot: { running: false }, llm: null, desk: null }
      if (payload.verb === 'other-computer-status') return remoteStatus
    }
    return { ok: true }
  })
  await hydrateStore([], unconfiguredRemote())
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  Reflect.deleteProperty(window, '__TAURI_INTERNALS__')
})

describe('UX600 other-computer accounts on Connect accounts sheet', () => {
  it('lists connected Instagram and YouTube accounts under Connected on <computer>, hides empty forms for them, and restores forms via Add another account', async () => {
    await hydrateStore(
      [],
      makeRemoteStatus(
        [
          remoteAccount({ id: 'rem_ig', platform: 'instagram', handle: 'studio_ig' }),
          remoteAccount({ id: 'rem_yt', platform: 'youtube', handle: 'studio_yt' }),
        ],
        'Studio PC',
      ),
    )

    render(<ConnectSetup />)

    const elsewhere = await screen.findByRole('region', { name: 'On Studio PC' })
    expect(within(elsewhere).getByText('Connected on Studio PC')).toBeTruthy()
    const items = within(elsewhere).getAllByRole('listitem')
    expect(items).toHaveLength(2)

    const igRow = items.find((li) => li.textContent?.includes('@studio_ig'))
    const ytRow = items.find((li) => li.textContent?.includes('@studio_yt'))
    expect(igRow).toBeTruthy()
    expect(ytRow).toBeTruthy()
    expect(igRow?.querySelector('svg.acc-mark-ig')).not.toBeNull()
    expect(ytRow?.querySelector('svg.acc-mark-yt')).not.toBeNull()

    // No empty sign-in form for Instagram or YouTube; TikTok still has its empty form.
    expect(screen.queryByRole('article', { name: 'Instagram' })).toBeNull()
    expect(screen.queryByRole('article', { name: 'YouTube' })).toBeNull()
    expect(screen.getByRole('article', { name: 'TikTok' })).toBeTruthy()

    // "Add another account" brings back empty forms for Instagram and YouTube.
    fireEvent.click(screen.getByRole('button', { name: 'Add another account', exact: true }))
    expect(screen.getByRole('article', { name: 'Instagram' })).toBeTruthy()
    expect(screen.getByRole('article', { name: 'YouTube' })).toBeTruthy()
    expect(screen.getByRole('article', { name: 'TikTok' })).toBeTruthy()
  })

  it('excludes disconnected or inactive remote accounts and does not list a locally present account twice', async () => {
    const localYt = {
      id: 'local_yt',
      platform: 'youtube',
      handle: 'shared_channel',
      state: 'connected',
    } as Account

    await hydrateStore(
      [localYt],
      makeRemoteStatus(
        [
          remoteAccount({ id: 'rem_ig_ok', platform: 'instagram', handle: 'remote_only_ig' }),
          remoteAccount({ id: 'rem_tt_disc', platform: 'tiktok', handle: 'broken_tt', state: 'sign_in_again', active_on_remote: true }),
          remoteAccount({ id: 'rem_ig_inactive', platform: 'instagram', handle: 'paused_ig', state: 'connected', active_on_remote: false }),
          remoteAccount({ id: 'rem_yt_dup', platform: 'youtube', handle: 'Shared_Channel', state: 'connected', active_on_remote: true }),
        ],
        'Workstation 2',
      ),
    )

    render(<ConnectSetup />)

    const elsewhere = await screen.findByRole('region', { name: 'On Workstation 2' })
    expect(within(elsewhere).getByText('Connected on Workstation 2')).toBeTruthy()
    const items = within(elsewhere).getAllByRole('listitem')
    expect(items).toHaveLength(1)
    expect(items[0].textContent).toContain('@remote_only_ig')
    expect(items[0].querySelector('svg.acc-mark-ig')).not.toBeNull()

    // Disconnected and inactive remote accounts must not appear as connected.
    expect(screen.queryByText(/@broken_tt/i)).toBeNull()
    expect(screen.queryByText(/@paused_ig/i)).toBeNull()

    // Locally present account appears only once (its local card), not also in the remote list.
    expect(within(elsewhere).queryByText(/@shared_channel/i)).toBeNull()
    expect(screen.getAllByText(/@shared_channel/i)).toHaveLength(1)
  })
})

describe('UX601 Needs you rows name marketplace, platform, and handle', () => {
  it('shows marketplace, platform, and handle on each Needs you row', async () => {
    run = {
      id: 'run-ux601',
      status: 'needs_you',
      detail: 'One step needs you.',
      markets: ['clipster', 'vyro', 'shoot'],
      links: {
        'clipster:tt1': {
          market: 'clipster',
          account: 'tt1',
          handle: 'name',
          platform: 'tiktok',
          status: 'needs_you',
          action: 'link',
          detail: 'Open Clipster to finish linking.',
        },
        'vyro:ig1': {
          market: 'vyro',
          account: 'ig1',
          handle: 'reel_star',
          platform: 'instagram',
          status: 'needs_you',
          action: 'link',
          detail: 'Open Vyro to finish linking.',
        },
        'shoot:yt1': {
          market: 'shoot',
          account: 'yt1',
          handle: 'vid_pro',
          platform: 'youtube',
          status: 'needs_you',
          action: 'link',
          detail: 'Open Try Shoot to finish linking.',
        },
      },
    }

    render(<ConnectSetup />)

    const list = await screen.findByRole('list', { name: 'Needs you' })
    expect(within(list).getByText('Clipster · TikTok @name')).toBeTruthy()
    expect(within(list).getByText('Vyro · Instagram @reel_star')).toBeTruthy()
    expect(within(list).getByText('Try Shoot · YouTube @vid_pro')).toBeTruthy()
  })
})

describe('UX602 Made this week checkbox on new social cards only', () => {
  it('shows Made this week unchecked by default on new social cards and never on existing or marketplace cards', async () => {
    const existingAccount = {
      id: 'saved-yt',
      platform: 'youtube',
      handle: 'existing_yt',
      state: 'sign_in_again',
    } as Account

    await hydrateStore([existingAccount], unconfiguredRemote())
    render(<ConnectSetup />)

    // New social cards (Instagram, TikTok) have "Made this week" off by default.
    for (const name of ['Instagram', 'TikTok']) {
      const card = within(screen.getByRole('article', { name }))
      const box = card.getByRole('checkbox', { name: 'Made this week' }) as HTMLInputElement
      expect(box.checked).toBe(false)
    }

    // Existing local social account card has no "Made this week" box.
    const existingCard = within(screen.getByRole('article', { name: 'YouTube · @existing_yt' }))
    expect(existingCard.queryByRole('checkbox', { name: 'Made this week' })).toBeNull()

    // Marketplace cards have no "Made this week" box.
    fireEvent.click(screen.getByRole('button', { name: 'Marketplace sign-in', exact: true }))
    for (const mName of ['Clipster', 'Vyro', 'Promote.fun', 'Try Shoot']) {
      const mCard = within(screen.getByRole('article', { name: mName }))
      expect(mCard.queryByRole('checkbox', { name: 'Made this week' })).toBeNull()
    }
  })

  it('sends newAccount true only when Made this week is ticked, for both Sign in and Open the tab', async () => {
    render(<ConnectSetup />)

    // 1. Sign in with Made this week OFF (Instagram)
    const igCard = within(screen.getByRole('article', { name: 'Instagram' }))
    fill(igCard, 'Public handle', 'ig_old')
    fill(igCard, 'Username or email', 'old@example.invalid')
    fill(igCard, 'Password', 'pw-old-123')
    fireEvent.click(igCard.getByRole('button', { name: 'Sign in', exact: true }))

    // 2. Sign in with Made this week ON (TikTok)
    const ttCard = within(screen.getByRole('article', { name: 'TikTok' }))
    fill(ttCard, 'Public handle', 'tt_fresh')
    fill(ttCard, 'Username or email', 'fresh@example.invalid')
    fill(ttCard, 'Password', 'pw-fresh-123')
    fireEvent.click(ttCard.getByRole('checkbox', { name: 'Made this week' }))
    fireEvent.click(ttCard.getByRole('button', { name: 'Sign in', exact: true }))

    // 3. Open the tab with Made this week OFF (YouTube)
    const ytCard = within(screen.getByRole('article', { name: 'YouTube' }))
    fireEvent.click(ytCard.getByRole('button', { name: 'Open the tab', exact: true }))
    await waitFor(() => expect(localActions()).toHaveLength(3))

    // 4. Open the tab with Made this week ON (YouTube, after the previous start completes)
    fireEvent.click(ytCard.getByRole('checkbox', { name: 'Made this week' }))
    fireEvent.click(ytCard.getByRole('button', { name: 'Open the tab', exact: true }))
    await waitFor(() => expect(localActions()).toHaveLength(4))
    const reqs = localActions().map(([, payload]) => payload.request)

    // Sign in unticked -> no newAccount: true
    expect(reqs[0]).toMatchObject({ kind: 'sign_in', target: 'instagram', manual: false })
    expect(reqs[0].newAccount).toBeUndefined()

    // Sign in ticked -> newAccount: true
    expect(reqs[1]).toMatchObject({ kind: 'sign_in', target: 'tiktok', manual: false, newAccount: true })

    // Open the tab unticked -> no newAccount: true
    expect(reqs[2]).toMatchObject({ kind: 'sign_in', target: 'youtube', manual: true })
    expect(reqs[2].newAccount).toBeUndefined()

    // Open the tab ticked -> newAccount: true
    expect(reqs[3]).toMatchObject({ kind: 'sign_in', target: 'youtube', manual: true, newAccount: true })
  })
})
