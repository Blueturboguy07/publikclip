// @vitest-environment jsdom
// Home layout switches between "accounts only" and the full desk with numbers:
// an open account dialog must stay open for the same account, keep user changes
// and keyboard focus, and Home must never show duplicated sections.
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/api', async (o) => ({ ...(await o<object>()), api: (await import('./fakes')).fakeApi }))
vi.mock('../src/desk/source', async () => {
  const f = await import('./fakes')
  return { readDesk: () => f.bot.read(), openLink: (u: string) => f.bot.open(u) }
})
vi.mock('@tauri-apps/api/event', () => ({ listen: async () => () => {} }))

import type { Account } from '../src/accounts/bridge'
import { refreshBotApp } from '../src/accounts/useBotApp'
import type { DeskAnswer, RawStatus } from '../src/desk/types'
import { answers, bot, calls, ok, resetFakes } from './fakes'
import { go, show } from './harness'
import { world } from './world'

const NO_ACCOUNTS: DeskAnswer = {
  ok: false,
  error: 'no_accounts',
  message: 'Connect an account to start.'
}

function makeAccount(
  id: string,
  handle: string,
  more: Partial<Account> = {}
): Account {
  return {
    id,
    platform: 'youtube',
    handle,
    active: true,
    posting: false,
    state: 'connected',
    state_why: null,
    views: null,
    posts_today: 0,
    daily_cap: 3,
    next_slot_at: null,
    warmup_day: null,
    warmup_days: null,
    ...more
  }
}

function makeBotStatus(accounts: Account[], desk: RawStatus | null = null) {
  return {
    ok: true,
    bot: {
      installed: true,
      running: true,
      pid: 4242,
      posting_on: accounts.some((a) => a.posting)
    },
    llm: 'publik',
    accounts,
    desk
  }
}

function firstPostsStatus(): RawStatus {
  const s = world()
  // Keep only our two local accounts so account rows match cleanly 1-to-1.
  const posts = (s.posts ?? []).filter((p) => p.account === 'zz_alpha' || p.account === 'zz_beta')
  return {
    ...s,
    posts,
    recent_posts: posts,
    post_plan: (s.post_plan ?? []).filter((p) => p.account === 'zz_alpha' || p.account === 'zz_beta')
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((r) => {
    resolve = r
  })
  return { promise, resolve }
}

const openDialogs = () => [...document.querySelectorAll<HTMLDialogElement>('dialog[open]')]
const openDialog = () => openDialogs()[0] ?? null
const rowOf = (id: string) => document.querySelector<HTMLElement>(`[data-account-id="${id}"]`)!

function assertNoDuplicatesOnHome(expectedIds: string[], expectedOpenDialogs: number) {
  expect(document.querySelectorAll('main')).toHaveLength(1)
  expect(document.querySelectorAll('section.acc-section')).toHaveLength(1)
  expect(document.querySelectorAll('.acc-table')).toHaveLength(1)
  expect(screen.getAllByRole('heading', { name: 'Accounts' })).toHaveLength(1)
  expect(screen.getAllByRole('heading', { name: 'Your business' })).toHaveLength(1)
  const ids = [...document.querySelectorAll<HTMLElement>('[data-account-id]')].map((el) =>
    el.getAttribute('data-account-id')
  )
  expect(ids).toEqual(expectedIds)
  expect(openDialogs()).toHaveLength(expectedOpenDialogs)
}

async function mountAccountsOnly(accounts: Account[]) {
  answers.botStatus = makeBotStatus(accounts, null)
  bot.read.mockResolvedValue(NO_ACCOUNTS)
  await act(async () => {
    await refreshBotApp()
  })
  show('home')
  await screen.findByText('No posts yet.')
  await screen.findByRole('heading', { name: 'Accounts' })
  expect(screen.queryByLabelText('Money')).toBeNull()
  assertNoDuplicatesOnHome(
    accounts.map((a) => a.id),
    0
  )
}

async function deliverLocalBotDesk(accounts: Account[], desk: RawStatus | null) {
  answers.botStatus = makeBotStatus(accounts, desk)
  await act(async () => {
    await refreshBotApp()
  })
}

beforeEach(() => {
  resetFakes()
  localStorage.clear()
  go.mockReset()
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

describe('Home account dialogs stay open when layout switches between accounts-only and full desk', () => {
  it('Disconnect dialog keeps the same account, checked option, and focus across accounts-only -> full desk -> accounts-only', async () => {
    const accounts = [
      makeAccount('zz_alpha', 'zz_alpha'),
      makeAccount('zz_beta', 'zz_beta')
    ]
    await mountAccountsOnly(accounts)
    const user = userEvent.setup()

    await user.click(within(rowOf('zz_beta')).getByRole('button', { name: /more actions/i }))
    await user.click(screen.getByRole('menuitem', { name: /^disconnect$/i }))

    const dlg = openDialog()
    expect(dlg).not.toBeNull()
    expect(within(dlg!).getByRole('heading', { name: /Disconnect zz_beta/i })).toBeTruthy()

    const purgeBox = within(dlg!).getByRole('checkbox', {
      name: /also delete saved browser session/i
    }) as HTMLInputElement
    await user.click(purgeBox)
    expect(purgeBox.checked).toBe(true)
    expect(document.activeElement).toBe(purgeBox)
    expect(dlg!.contains(document.activeElement)).toBe(true)

    // First posts arrive: Home switches from accounts-only to full desk with numbers.
    await deliverLocalBotDesk(accounts, firstPostsStatus())
    await screen.findByLabelText('Money')
    expect(screen.queryByText('No posts yet.')).toBeNull()
    expect(within(screen.getByLabelText('Money')).getByText('$41.25')).toBeTruthy()

    expect(openDialog()).toBe(dlg)
    expect(within(dlg!).getByRole('heading', { name: /Disconnect zz_beta/i })).toBeTruthy()
    expect(purgeBox.isConnected).toBe(true)
    expect(purgeBox.checked).toBe(true)
    expect(document.activeElement).toBe(purgeBox)
    expect(dlg!.contains(document.activeElement)).toBe(true)
    assertNoDuplicatesOnHome(['zz_alpha', 'zz_beta'], 1)

    // Home changes back from full desk to accounts-only.
    await deliverLocalBotDesk(accounts, null)
    await screen.findByText('No posts yet.')
    expect(screen.queryByLabelText('Money')).toBeNull()

    expect(openDialog()).toBe(dlg)
    expect(within(dlg!).getByRole('heading', { name: /Disconnect zz_beta/i })).toBeTruthy()
    expect(purgeBox.isConnected).toBe(true)
    expect(purgeBox.checked).toBe(true)
    expect(document.activeElement).toBe(purgeBox)
    expect(dlg!.contains(document.activeElement)).toBe(true)
    assertNoDuplicatesOnHome(['zz_alpha', 'zz_beta'], 1)
  })

  it('Reconnect (Sign in again) dialog keeps the same account, active channel picker session, and focus across both layout changes', async () => {
    const accounts = [
      makeAccount('zz_alpha', 'zz_alpha'),
      makeAccount('zz_beta', 'zz_beta')
    ]
    answers['bot_app:account-signin-start'] = {
      ok: true,
      session_id: 'sess-beta-1',
      platform: 'youtube',
      status: 'waiting',
      detail: 'Browser window open.'
    }
    answers['bot_app:account-signin-status'] = {
      ok: true,
      session_id: 'sess-beta-1',
      platform: 'youtube',
      status: 'pick_channel',
      progress_pct: 100,
      detail: 'Choose a YouTube channel.',
      channels: [
        { channel_id: 'UC_BETA_1', handle: 'zz_beta_main', title: 'Beta Main' },
        { channel_id: 'UC_BETA_2', handle: 'zz_beta_clips', title: 'Beta Clips' }
      ],
      account: null,
      handle_seen: null,
      expected_handle: 'zz_beta',
      error: null,
      code: null
    }

    await mountAccountsOnly(accounts)
    const user = userEvent.setup()

    await user.click(within(rowOf('zz_beta')).getByRole('button', { name: /more actions/i }))
    await user.click(screen.getByRole('menuitem', { name: /^sign in again$/i }))

    const dlg = openDialog()
    expect(dlg).not.toBeNull()
    expect(dlg!.getAttribute('aria-label')).toBe('Sign in to zz_beta')

    // Wait for the real poll timer (350ms) to populate the channel picker inside the dialog.
    const secondChannelBtn = await within(dlg!).findByRole('button', { name: /Beta Clips/i })
    secondChannelBtn.focus()
    expect(document.activeElement).toBe(secondChannelBtn)
    expect(dlg!.contains(document.activeElement)).toBe(true)

    expect(calls.filter((c) => c === 'bot_app:account-signin-start')).toHaveLength(1)
    expect(calls.filter((c) => c === 'bot_app:account-signin-cancel')).toHaveLength(0)

    // First posts arrive: accounts-only -> full desk.
    await deliverLocalBotDesk(accounts, firstPostsStatus())
    await screen.findByLabelText('Money')
    expect(screen.queryByText('No posts yet.')).toBeNull()

    expect(openDialog()).toBe(dlg)
    expect(dlg!.getAttribute('aria-label')).toBe('Sign in to zz_beta')
    expect(within(dlg!).getByRole('button', { name: /Beta Clips/i })).toBe(secondChannelBtn)
    expect(document.activeElement).toBe(secondChannelBtn)
    expect(dlg!.contains(document.activeElement)).toBe(true)
    expect(calls.filter((c) => c === 'bot_app:account-signin-start')).toHaveLength(1)
    expect(calls.filter((c) => c === 'bot_app:account-signin-cancel')).toHaveLength(0)
    assertNoDuplicatesOnHome(['zz_alpha', 'zz_beta'], 1)

    // Home changes back: full desk -> accounts-only.
    await deliverLocalBotDesk(accounts, null)
    await screen.findByText('No posts yet.')
    expect(screen.queryByLabelText('Money')).toBeNull()

    expect(openDialog()).toBe(dlg)
    expect(dlg!.getAttribute('aria-label')).toBe('Sign in to zz_beta')
    expect(within(dlg!).getByRole('button', { name: /Beta Clips/i })).toBe(secondChannelBtn)
    expect(document.activeElement).toBe(secondChannelBtn)
    expect(dlg!.contains(document.activeElement)).toBe(true)
    expect(calls.filter((c) => c === 'bot_app:account-signin-start')).toHaveLength(1)
    expect(calls.filter((c) => c === 'bot_app:account-signin-cancel')).toHaveLength(0)
    assertNoDuplicatesOnHome(['zz_alpha', 'zz_beta'], 1)
  })

  it('Turn posting on dialog keeps unticked account choices and focus across both layout changes', async () => {
    const accounts = [
      makeAccount('zz_alpha', 'zz_alpha', { posting: true }),
      makeAccount('zz_beta', 'zz_beta', { posting: false })
    ]
    await mountAccountsOnly(accounts)
    const user = userEvent.setup()

    await user.click(within(rowOf('zz_beta')).getByRole('switch', { name: /Posting for zz_beta/i }))

    const dlg = openDialog()
    expect(dlg).not.toBeNull()
    expect(within(dlg!).getByRole('heading', { name: 'Turn posting on' })).toBeTruthy()

    const alphaBox = within(dlg!).getByRole('checkbox', { name: /zz_alpha/i }) as HTMLInputElement
    const betaBox = within(dlg!).getByRole('checkbox', { name: /zz_beta/i }) as HTMLInputElement
    expect(alphaBox.checked).toBe(true)
    expect(betaBox.checked).toBe(true)

    await user.click(alphaBox)
    expect(alphaBox.checked).toBe(false)
    expect(betaBox.checked).toBe(true)
    expect(document.activeElement).toBe(alphaBox)

    // First posts arrive: accounts-only -> full desk.
    await deliverLocalBotDesk(accounts, firstPostsStatus())
    await screen.findByLabelText('Money')

    expect(openDialog()).toBe(dlg)
    expect(alphaBox.isConnected).toBe(true)
    expect(alphaBox.checked).toBe(false)
    expect(betaBox.checked).toBe(true)
    expect(document.activeElement).toBe(alphaBox)
    expect(dlg!.contains(document.activeElement)).toBe(true)
    assertNoDuplicatesOnHome(['zz_alpha', 'zz_beta'], 1)

    // Home changes back: full desk -> accounts-only.
    await deliverLocalBotDesk(accounts, null)
    await screen.findByText('No posts yet.')
    expect(screen.queryByLabelText('Money')).toBeNull()

    expect(openDialog()).toBe(dlg)
    expect(alphaBox.isConnected).toBe(true)
    expect(alphaBox.checked).toBe(false)
    expect(betaBox.checked).toBe(true)
    expect(document.activeElement).toBe(alphaBox)
    expect(dlg!.contains(document.activeElement)).toBe(true)
    assertNoDuplicatesOnHome(['zz_alpha', 'zz_beta'], 1)
  })

  it('Account guide dialog keeps the selected platform tab and focus across both layout changes', async () => {
    const accounts = [
      makeAccount('zz_alpha', 'zz_alpha'),
      makeAccount('zz_beta', 'zz_beta')
    ]
    await mountAccountsOnly(accounts)
    const user = userEvent.setup()

    await user.click(screen.getByRole('button', { name: 'No account yet?' }))
    const dlg = openDialog()
    expect(dlg).not.toBeNull()

    const tiktokTab = within(dlg!).getByRole('tab', { name: /TikTok/i })
    await user.click(tiktokTab)
    expect(tiktokTab.getAttribute('aria-selected')).toBe('true')
    expect(document.activeElement).toBe(tiktokTab)

    // First posts arrive: accounts-only -> full desk.
    await deliverLocalBotDesk(accounts, firstPostsStatus())
    await screen.findByLabelText('Money')

    expect(openDialog()).toBe(dlg)
    expect(tiktokTab.isConnected).toBe(true)
    expect(tiktokTab.getAttribute('aria-selected')).toBe('true')
    expect(document.activeElement).toBe(tiktokTab)
    expect(dlg!.contains(document.activeElement)).toBe(true)
    assertNoDuplicatesOnHome(['zz_alpha', 'zz_beta'], 1)

    // Home changes back: full desk -> accounts-only.
    await deliverLocalBotDesk(accounts, null)
    await screen.findByText('No posts yet.')

    expect(openDialog()).toBe(dlg)
    expect(tiktokTab.isConnected).toBe(true)
    expect(tiktokTab.getAttribute('aria-selected')).toBe('true')
    expect(document.activeElement).toBe(tiktokTab)
    expect(dlg!.contains(document.activeElement)).toBe(true)
    assertNoDuplicatesOnHome(['zz_alpha', 'zz_beta'], 1)
  })

  it('Text typed on Home stays with focus across both layout changes and nothing appears twice', async () => {
    const accounts = [
      makeAccount('zz_alpha', 'zz_alpha'),
      makeAccount('zz_beta', 'zz_beta')
    ]
    await mountAccountsOnly(accounts)
    const user = userEvent.setup()

    const input = screen.getByLabelText('Your website or @handle') as HTMLInputElement
    await user.click(input)
    await user.type(input, '@zz_draft_brand')
    expect(input.value).toBe('@zz_draft_brand')
    expect(document.activeElement).toBe(input)

    // First posts arrive: accounts-only -> full desk.
    await deliverLocalBotDesk(accounts, firstPostsStatus())
    await screen.findByLabelText('Money')

    expect(input.isConnected).toBe(true)
    expect(input.value).toBe('@zz_draft_brand')
    expect(document.activeElement).toBe(input)
    assertNoDuplicatesOnHome(['zz_alpha', 'zz_beta'], 0)

    // Home changes back: full desk -> accounts-only.
    await deliverLocalBotDesk(accounts, null)
    await screen.findByText('No posts yet.')

    expect(input.isConnected).toBe(true)
    expect(input.value).toBe('@zz_draft_brand')
    expect(document.activeElement).toBe(input)
    assertNoDuplicatesOnHome(['zz_alpha', 'zz_beta'], 0)
  })

  it('Disconnect dialog stays open when the first posts arrive via the 3-minute desk refresh', async () => {
    vi.useFakeTimers()
    localStorage.setItem('desk.readable', '1')
    const accounts = [
      makeAccount('zz_alpha', 'zz_alpha'),
      makeAccount('zz_beta', 'zz_beta')
    ]
    answers.botStatus = makeBotStatus(accounts, null)
    const nextRead = deferred<DeskAnswer>()
    bot.read.mockResolvedValueOnce(NO_ACCOUNTS).mockReturnValueOnce(nextRead.promise)

    await act(async () => {
      await refreshBotApp()
    })
    show('home')
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50)
    })
    expect(screen.getByText('No posts yet.')).toBeTruthy()
    expect(screen.queryByLabelText('Money')).toBeNull()

    fireEvent.click(within(rowOf('zz_beta')).getByRole('button', { name: /more actions/i }))
    fireEvent.click(screen.getByRole('menuitem', { name: /^disconnect$/i }))

    const dlg = openDialog()
    expect(dlg).not.toBeNull()
    const purgeBox = within(dlg!).getByRole('checkbox', {
      name: /also delete saved browser session/i
    }) as HTMLInputElement
    fireEvent.click(purgeBox)
    purgeBox.focus()
    expect(purgeBox.checked).toBe(true)
    expect(document.activeElement).toBe(purgeBox)

    // 3-minute automatic refresh starts reading the bot over async IPC.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3 * 60_000)
    })
    expect(bot.read).toHaveBeenCalledTimes(2)

    // First posts arrive from the bot.
    await act(async () => {
      nextRead.resolve(ok(firstPostsStatus()))
      await Promise.resolve()
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50)
    })

    expect(screen.getByLabelText('Money')).toBeTruthy()
    expect(screen.queryByText('No posts yet.')).toBeNull()
    expect(openDialog()).toBe(dlg)
    expect(within(dlg!).getByRole('heading', { name: /Disconnect zz_beta/i })).toBeTruthy()
    expect(purgeBox.isConnected).toBe(true)
    expect(purgeBox.checked).toBe(true)
    expect(document.activeElement).toBe(purgeBox)
    expect(dlg!.contains(document.activeElement)).toBe(true)
    assertNoDuplicatesOnHome(['zz_alpha', 'zz_beta'], 1)
  })

  it('Reconnect dialog stays open when sign-in completes and the automatic desk re-read brings the first posts', async () => {
    const alphaBefore = makeAccount('zz_alpha', 'zz_alpha', { state: 'sign_in_again' })
    const alphaAfter = makeAccount('zz_alpha', 'zz_alpha', { state: 'connected' })
    const beta = makeAccount('zz_beta', 'zz_beta', { state: 'connected' })

    const secondDeskRead = deferred<DeskAnswer>()
    answers.botStatus = makeBotStatus([alphaBefore, beta], null)
    bot.read.mockResolvedValueOnce(NO_ACCOUNTS).mockReturnValueOnce(secondDeskRead.promise)

    answers['bot_app:account-signin-start'] = {
      ok: true,
      session_id: 'sess-alpha-1',
      platform: 'youtube',
      status: 'waiting',
      detail: 'Browser window open.'
    }
    answers['bot_app:account-signin-status'] = {
      ok: true,
      session_id: 'sess-alpha-1',
      platform: 'youtube',
      status: 'waiting',
      progress_pct: 100,
      detail: 'Waiting for sign-in.',
      channels: [],
      account: null,
      handle_seen: null,
      expected_handle: 'zz_alpha',
      error: null,
      code: null
    }

    await act(async () => {
      await refreshBotApp()
    })
    show('home')
    await screen.findByText('No posts yet.')
    expect(screen.queryByLabelText('Money')).toBeNull()

    const user = userEvent.setup()
    await user.click(within(rowOf('zz_alpha')).getByRole('button', { name: /^sign in again$/i }))

    const dlg = openDialog()
    expect(dlg).not.toBeNull()
    expect(dlg!.getAttribute('aria-label')).toBe('Sign in to zz_alpha')
    expect(dlg!.contains(document.activeElement)).toBe(true)

    // Sign-in finishes: poll updates botApp accounts (sign_in_again -> connected),
    // which causes useDesk to automatically re-read the bot.
    answers.botStatus = makeBotStatus([alphaAfter, beta], null)
    answers['bot_app:account-signin-status'] = {
      ok: true,
      session_id: 'sess-alpha-1',
      platform: 'youtube',
      status: 'connected',
      progress_pct: 100,
      detail: 'Connected.',
      channels: [],
      account: alphaAfter,
      handle_seen: 'zz_alpha',
      expected_handle: 'zz_alpha',
      error: null,
      code: null
    }

    await waitFor(() => {
      expect(bot.read).toHaveBeenCalledTimes(2)
    })

    // First posts arrive from the bot while the reconnect dialog is still open.
    await act(async () => {
      secondDeskRead.resolve(ok(firstPostsStatus()))
      await Promise.resolve()
    })

    await screen.findByLabelText('Money')
    expect(screen.queryByText('No posts yet.')).toBeNull()
    expect(openDialog()).toBe(dlg)
    expect(dlg!.getAttribute('aria-label')).toBe('Sign in to zz_alpha')
    expect(within(dlg!).getByRole('button', { name: /Turn posting on/i })).toBeTruthy()
    expect(dlg!.contains(document.activeElement)).toBe(true)
    assertNoDuplicatesOnHome(['zz_alpha', 'zz_beta'], 1)
  })
})
