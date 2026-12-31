// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { execFileSync } from 'node:child_process'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ConnectDialog } from '../src/accounts/ConnectDialog'
import { ConnectEverythingButton, ConnectSetup } from '../src/accounts/ConnectSetup'
import type { Account } from '../src/accounts/bridge'
import { refreshBotApp } from '../src/accounts/useBotApp'

const ipc = vi.hoisted(() => ({ invoke: vi.fn() }))
vi.mock('@tauri-apps/api/core', async (original) => ({
  ...await original<typeof import('@tauri-apps/api/core')>(),
  invoke: ipc.invoke,
  isTauri: () => true,
}))

const password = 'Synthetic-"🦊"+%\\secret'
const code = '9182746350'
const markets = ['clipster', 'vyro', 'tryshoot', 'promotefun']
const existing = { id: 'saved-yt', platform: 'youtube', handle: 'saved_channel', state: 'sign_in_again' } as Account
const dialogHasModal = typeof HTMLDialogElement.prototype.showModal === 'function'

interface Attempt {
  session: string
  kind?: string
  target: string
  existing?: string
  status: string
  detail: string
  account?: { id: string; handle: string; platform: string }
}

let attempts: Attempt[]
let run: Record<string, unknown> | null
let seq: number

function byCard(name = 'YouTube') {
  return within(screen.getByRole('article', { name }))
}

function click(name: string, scope: Pick<typeof screen, 'getByRole'> = screen) {
  fireEvent.click(scope.getByRole('button', { name, exact: true }))
}

function fill(scope: ReturnType<typeof within>, label: string, value: string) {
  const field = scope.getByLabelText(label) as HTMLInputElement
  fireEvent.change(field, { target: { value } })
  return field
}

function enter(scope: ReturnType<typeof within>, suffix: string, handle = true) {
  if (handle) fill(scope, 'Public handle', 'public_' + suffix)
  fill(scope, 'Username or email', 'person_' + suffix + '@example.invalid')
  return fill(scope, 'Password', password)
}

function actions() {
  return ipc.invoke.mock.calls.filter(([name, payload]) =>
    name === 'connect_local' || name === 'connect_local_code' ||
    name === 'bot_app' && String(payload?.verb).startsWith('connect-') && payload.verb !== 'connect-run-status',
  )
}

function secretVariants(secret: string) {
  const buf = Buffer.from(secret, 'utf8')
  return [
    secret,
    encodeURIComponent(secret),
    buf.toString('base64'),
    buf.toString('base64url'),
    JSON.stringify(secret).slice(1, -1),
  ]
}

function assertNoSecretIn(surfaceName: string, text: string, secrets = [password, code]) {
  for (const secret of secrets) {
    for (const token of secretVariants(secret)) {
      expect(text.includes(token), `secret leaked in ${surfaceName}`).toBe(false)
    }
  }
}

beforeEach(async () => {
  attempts = []
  run = null
  seq = 0
  localStorage.clear()
  sessionStorage.clear()
  vi.stubGlobal('__TAURI_INTERNALS__', {})
  Object.defineProperty(window, '__TAURI_INTERNALS__', { configurable: true, value: {} })
  if (!dialogHasModal) {
    Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
      configurable: true,
      value(this: HTMLDialogElement) { this.open = true },
    })
  }
  vi.spyOn(crypto, 'randomUUID').mockImplementation(() => `55555555-2345-4567-89ab-${String(++seq).padStart(12, '0')}`)
  ipc.invoke.mockReset()
  ipc.invoke.mockImplementation(async (name: string, payload: { verb?: string }) => {
    if (name === 'bot_app') {
      if (payload.verb === 'connect-run-status') return { ok: true, run, attempts: [...attempts] }
      if (payload.verb === 'status') return { ok: true, accounts: [], bot: { running: false }, llm: null }
      if (payload.verb === 'other-computer-status') return { ok: true, configured: false }
    }
    return { ok: true }
  })
  await refreshBotApp()
  ipc.invoke.mockClear()
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  Reflect.deleteProperty(window, '__TAURI_INTERNALS__')
  if (!dialogHasModal) Reflect.deleteProperty(HTMLDialogElement.prototype, 'showModal')
})

describe('UX200 and UX203 desktop sign-in', () => {
  it('opens the real sheet in one click, with one typed form and one tab action per social', async () => {
    render(<ConnectEverythingButton />)
    click('Connect everything')
    expect(await screen.findByRole('heading', { name: 'Connect accounts' })).toBeTruthy()
    for (const name of ['YouTube', 'Instagram', 'TikTok']) {
      const card = byCard(name)
      for (const label of ['Public handle', 'Username or email', 'Password']) {
        expect(card.getAllByLabelText(label)).toHaveLength(1)
      }
      expect(card.getAllByRole('button', { name: 'Sign in', exact: true })).toHaveLength(1)
      expect(card.getAllByRole('button', { name: 'Open the tab' })).toHaveLength(1)
      expect((card.getByLabelText('Password') as HTMLInputElement).value).toBe('')
    }
    expect(actions()).toEqual([])
  })

  it.each([
    ['missing handle', false, true, true],
    ['missing login', true, false, true],
    ['missing password', true, true, false],
  ])('refuses incomplete new-account sign-in (%s) without calling IPC', async (_label, hasHandle, hasLogin, hasPass) => {
    render(<ConnectSetup />)
    const card = byCard('YouTube')
    if (hasHandle) fill(card, 'Public handle', 'public_yt')
    if (hasLogin) fill(card, 'Username or email', 'person@example.invalid')
    if (hasPass) fill(card, 'Password', password)
    click('Sign in', card)
    await act(async () => {})
    expect(actions()).toEqual([])
  })

  it.each([
    ['missing login', false, true],
    ['missing password', true, false],
  ])('refuses incomplete existing-account sign-in (%s) without calling IPC', async (_label, hasLogin, hasPass) => {
    render(<ConnectSetup existing={existing} />)
    const card = byCard('YouTube · @saved_channel')
    if (hasLogin) fill(card, 'Username or email', 'person@example.invalid')
    if (hasPass) fill(card, 'Password', password)
    click('Sign in', card)
    await act(async () => {})
    expect(actions()).toEqual([])
  })

  it('submits an existing account in one click, binds the saved ID, and clears the secret immediately', async () => {
    render(<ConnectSetup existing={existing} />)
    const card = byCard('YouTube · @saved_channel')
    expect(card.queryByLabelText('Public handle')).toBeNull()
    const field = enter(card, 'reauth', false)
    click('Sign in', card)
    expect(field.value).toBe('')
    expect(actions()).toEqual([['connect_local', { request: {
      kind: 'sign_in', target: 'youtube', session: expect.any(String), manual: false,
      accountId: 'saved-yt', handle: undefined, login: 'person_reauth@example.invalid', password,
    } }]])
    await waitFor(() => expect(card.getByRole('button', { name: 'Sign in' })).toBeTruthy())
  })

  it('opens the tab in one click without forwarding even partially typed credentials', async () => {
    render(<ConnectSetup />)
    const card = byCard()
    const field = enter(card, 'manual')
    click('Open the tab', card)
    expect(field.value).toBe('')
    expect(actions()).toEqual([['connect_local', { request: {
      kind: 'sign_in', target: 'youtube', session: expect.any(String), manual: true, accountId: undefined,
    } }]])
    await act(async () => {})
  })

  it('signing in a single account never implicitly starts marketplace linking', async () => {
    render(<ConnectSetup />)
    const card = byCard('Instagram')
    enter(card, 'ig_only')
    click('Sign in', card)
    await act(async () => {})
    expect(actions()).toHaveLength(1)
    expect(actions()[0][0]).toBe('connect_local')
    expect(actions()[0][1].request.kind).toBe('sign_in')
    expect(actions().some(([n, p]) => p?.request?.kind === 'approve' || (n === 'bot_app' && p?.verb === 'connect-run-start'))).toBe(false)
  })

  it('uses two total clicks from the launcher button to open, submit all entered accounts, and approve marketplaces', async () => {
    render(<ConnectEverythingButton />)
    // Click 1: open sheet
    click('Connect everything')
    await screen.findByRole('heading', { name: 'Connect accounts' })
    const dialog = within(screen.getByRole('dialog'))
    const yt = enter(within(dialog.getByRole('article', { name: 'YouTube' })), 'yt')
    const ig = enter(within(dialog.getByRole('article', { name: 'Instagram' })), 'ig')
    // Click 2: Connect everything inside the sheet
    click('Connect everything', dialog)
    await waitFor(() => expect(actions()).toHaveLength(3))
    const requests = actions().map(([, payload]) => payload.request)
    expect(requests.slice(0, 2)).toEqual([
      expect.objectContaining({ target: 'youtube', handle: 'public_yt', password, manual: false }),
      expect.objectContaining({ target: 'instagram', handle: 'public_ig', password, manual: false }),
    ])
    expect(requests[0].session).not.toBe(requests[1].session)
    expect(requests[2]).toEqual({ kind: 'approve', attempts: [requests[0].session, requests[1].session], markets })
    expect([yt.value, ig.value]).toEqual(['', ''])
  })

  it('mounts the real ConnectSetup inside the real ConnectDialog', async () => {
    render(<ConnectDialog existing={existing} onClose={vi.fn()} />)
    const card = within(await screen.findByRole('article', { name: 'YouTube · @saved_channel' }))
    expect(card.getByRole('button', { name: 'Sign in', exact: true })).toBeTruthy()
    expect(card.getByRole('button', { name: 'Open the tab', exact: true })).toBeTruthy()
  })
})

describe('UX201 and UX202 live progress and all seven states', () => {
  it.each([
    ['signing_in', { role: 'status', form: false, code: false, open: false, stop: true, done: false }],
    ['code_needed', { role: 'status', form: false, code: true, open: true, stop: true, done: false }],
    ['needs_you', { role: 'status', form: false, code: false, open: true, stop: true, done: false }],
    ['tab_open', { role: 'status', form: false, code: false, open: false, stop: true, done: false }],
    ['connected', { role: null, form: false, code: false, open: false, stop: false, done: true }],
    ['failed', { role: 'alert', form: true, code: false, open: true, stop: false, done: false }],
    ['stopped', { role: 'status', form: true, code: false, open: true, stop: false, done: false }],
  ])('renders the distinct UX202 controls and role for account state "%s"', async (status, shape) => {
    const detail = 'Detail for ' + status
    attempts = [{ session: 'state-session', target: 'youtube', status, detail }]
    render(<ConnectSetup />)
    const card = byCard('YouTube')
    if (shape.done) {
      expect(await card.findByText('Done')).toBeTruthy()
    } else {
      expect(await card.findByText(detail)).toBeTruthy()
      expect(card.getByRole(shape.role!).textContent).toBe(detail)
    }
    expect(Boolean(card.queryByLabelText('Password'))).toBe(shape.form)
    expect(Boolean(card.queryByLabelText('One-time code'))).toBe(shape.code)
    expect(Boolean(card.queryByRole('button', { name: 'Open the tab', exact: true }))).toBe(shape.open)
    expect(Boolean(card.queryByRole('button', { name: 'Stop sign-in', exact: true }))).toBe(shape.stop)
  })

  it.each([
    ['signing_in', 'Signing in'],
    ['code_needed', 'Enter the code'],
    ['needs_you', 'Needs you'],
    ['tab_open', 'Tab open'],
    ['failed', 'Failed'],
    ['stopped', 'Stopped'],
  ])('falls back to plain-English UX202 text for "%s" when detail is empty', async (status, expectedLabel) => {
    attempts = [{ session: 'empty-detail-sess', target: 'youtube', status, detail: '' }]
    render(<ConnectSetup />)
    const card = byCard('YouTube')
    await waitFor(() => expect(card.queryByRole('status') ?? card.queryByRole('alert')).toBeTruthy())
    const statusEl = card.queryByRole('status') ?? card.queryByRole('alert')
    expect(statusEl?.textContent).toContain(expectedLabel)
  })

  it.each(['signing_in', 'needs_you', 'tab_open', 'failed', 'stopped'])(
    'renders no code input when the latest state is %s',
    async (status) => {
      attempts = [
        { session: 'stale', target: 'youtube', status: 'code_needed', detail: 'Old challenge' },
        { session: 'current', target: 'youtube', status, detail: 'Latest attempt' },
      ]
      render(<ConnectSetup />)
      const card = byCard()
      expect(await card.findByText('Latest attempt')).toBeTruthy()
      expect(card.queryByLabelText('One-time code')).toBeNull()
      expect(card.queryByText('Old challenge')).toBeNull()
      if (status === 'failed') {
        expect(card.getByRole('alert').textContent).toBe('Latest attempt')
        expect((card.getByLabelText('Password') as HTMLInputElement).value).toBe('')
      }
    },
  )

  it.each(['signing_in', 'code_needed', 'needs_you', 'tab_open'])(
    'stops an active %s attempt in one click through connect-signin-control',
    async (status) => {
      attempts = [{ session: 'active-stop-sess', target: 'youtube', status, detail: 'Working' }]
      render(<ConnectSetup />)
      const card = byCard('YouTube')
      await card.findByRole('button', { name: 'Stop sign-in', exact: true })
      click('Stop sign-in', card)
      expect(actions()).toEqual([['bot_app', {
        verb: 'connect-signin-control',
        args: ['--session', 'active-stop-sess', '--action', 'stop'],
      }]])
      await act(async () => {})
    },
  )

  it('shows one code field on the challenged card and clears it before the dedicated IPC resolves', async () => {
    attempts = [{ session: 'code-session', target: 'youtube', status: 'code_needed', detail: 'Enter the code.' }]
    render(<ConnectSetup />)
    const card = byCard()
    await card.findByLabelText('One-time code')
    expect(screen.getAllByLabelText('One-time code')).toHaveLength(1)
    expect(card.queryByLabelText('Password', { exact: true })).toBeNull()
    const field = fill(card, 'One-time code', code)
    expect(field.type).toBe('password')
    expect(field.autocomplete).toBe('off')
    click('Send code', card)
    expect(field.value).toBe('')
    expect(actions()).toEqual([['connect_local_code', { session: 'code-session', code }]])
    await act(async () => {})
  })

  it('opens the latest security handoff in one click through the fixed verb', async () => {
    attempts = [
      { session: 'retired', target: 'youtube', status: 'needs_you', detail: 'Previous check' },
      { session: 'current', target: 'youtube', status: 'needs_you', detail: 'Use your passkey' },
      { session: 'other-card', target: 'instagram', status: 'needs_you', detail: 'Other check' },
    ]
    render(<ConnectSetup />)
    const card = byCard()
    await card.findByText('Use your passkey')
    click('Open the tab', card)
    expect(actions()).toEqual([['bot_app', { verb: 'connect-signin-control',
      args: ['--session', 'current', '--action', 'open'] }]])
    await act(async () => {})
  })

  it('notifies onConnected once with the saved Account when a started sign-in connects', async () => {
    const saved = { id: 'yt_public_live_conn', platform: 'youtube', handle: 'public_live_conn', state: 'connected' } as Account
    const onConnected = vi.fn()
    ipc.invoke.mockImplementation(async (name: string, payload: { verb?: string }) => {
      if (name === 'bot_app') {
        if (payload.verb === 'connect-run-status') return { ok: true, run, attempts: [...attempts] }
        if (payload.verb === 'status') return { ok: true, accounts: [saved], bot: { running: false }, llm: null }
        if (payload.verb === 'other-computer-status') return { ok: true, configured: false }
      }
      return { ok: true }
    })
    render(<ConnectSetup onConnected={onConnected} />)
    await waitFor(() => expect(ipc.invoke).toHaveBeenCalled())
    const card = byCard('YouTube')
    enter(card, 'live_conn')
    attempts = [{
      session: '55555555-2345-4567-89ab-000000000001', target: 'youtube', status: 'connected', detail: 'Done.',
      account: { id: saved.id, handle: saved.handle, platform: 'youtube' },
    }]
    click('Sign in', card)
    await waitFor(() => expect(onConnected).toHaveBeenCalledTimes(1))
    expect(onConnected).toHaveBeenCalledWith(saved)
  })
})

describe('UX202 approval, marketplace link states, handoffs and resume', () => {
  it('explains both consent actions before one click approves the selected marketplaces', async () => {
    render(<ConnectSetup />)
    expect(screen.getByText(/approves standard access.*temporarily adds verification codes/i)).toBeTruthy()
    expect(actions()).toEqual([])
    click('Marketplace sign-in')
    fireEvent.click(screen.getByRole('checkbox', { name: 'Clipster' }))
    fireEvent.click(screen.getByRole('checkbox', { name: 'Content Rewards' }))
    click('Connect everything')
    await waitFor(() => expect(actions()).toEqual([['connect_local', { request: {
      kind: 'approve', attempts: [], markets: ['vyro', 'tryshoot', 'promotefun', 'contentrewards'],
    } }]]))
  })

  it('surfaces plain-English desktop worker refusal errors as an alert', async () => {
    ipc.invoke.mockImplementation(async (name: string, payload: { verb?: string }) => {
      if (name === 'connect_local') return { ok: false, error: 'Pick at least one marketplace.' }
      if (name === 'bot_app' && payload.verb === 'connect-run-status') return { ok: true, run, attempts: [...attempts] }
      return { ok: true }
    })
    render(<ConnectSetup />)
    click('Connect everything')
    expect((await screen.findByRole('alert')).textContent).toContain('Pick at least one marketplace.')
  })

  it('stops a running setup in one click through the fixed stop verb', async () => {
    run = { id: 'run', status: 'running', detail: 'Linking', markets, attempts: [], links: {} }
    render(<ConnectSetup />)
    await screen.findByRole('button', { name: 'Stop setup' })
    expect(screen.queryByRole('button', { name: 'Continue setup' })).toBeNull()
    click('Stop setup')
    expect(actions()).toEqual([['bot_app', { verb: 'connect-run-stop', args: [] }]])
    await act(async () => {})
  })

  it('shows the pending pair and resumes the saved selection in one click', async () => {
    run = { id: 'run', status: 'paused', detail: 'Paused by user', markets: ['vyro'], attempts: [], links: {
      'vyro:saved-yt': { market: 'vyro', account: 'saved-yt', handle: 'saved_channel', platform: 'youtube',
        status: 'needs_you', action: 'provider_signin', detail: 'Finish provider sign-in' },
      'promote:saved-yt': { market: 'promote', account: 'saved-yt', handle: 'saved_channel', platform: 'youtube',
        status: 'connected', detail: 'Done.' },
    } }
    render(<ConnectSetup />)
    await screen.findByText('Finish provider sign-in')
    const issues = within(screen.getByRole('list', { name: 'Needs you' }))
    expect(issues.getByText(/Vyro.*saved_channel/)).toBeTruthy()
    expect(issues.queryByText(/Promote\.fun/)).toBeNull()
    expect(issues.getAllByRole('button', { name: 'Open the tab' })).toHaveLength(1)
    click('Continue setup')
    await waitFor(() => expect(actions()).toEqual([['bot_app', { verb: 'connect-run-start', args: [] }]]))
  })

  it.each([
    ['provider_signin', 'follow_up', 'vyro', 'saved-ig', 'Confirm Instagram password'],
    ['edit_profile', 'follow_up', 'vyro', 'saved-yt', 'Remove the verification code from your bio'],
    ['market_signin', 'sign_in', 'vyro', undefined, 'Sign in to Vyro to continue'],
  ])('opens a handoff tab in one click for marketplace action=%s without sending credentials', async (
    actionKind, expectedKind, expectedTarget, expectedAccountId, detail
  ) => {
    const platform = actionKind === 'provider_signin' ? 'instagram' : 'youtube'
    const acctId = actionKind === 'provider_signin' ? 'saved-ig' : 'saved-yt'
    run = { id: 'run-handoff', status: 'needs_you', detail: 'Finish the remaining connections.', markets: ['vyro'], attempts: [], links: {
      ['vyro:' + acctId]: {
        market: 'vyro', account: acctId, handle: 'creator_one', platform,
        status: 'needs_you', action: actionKind, detail,
      },
    } }
    render(<ConnectSetup />)
    const issues = within(await screen.findByRole('list', { name: 'Needs you' }))
    expect(issues.getByText(detail)).toBeTruthy()
    click('Open the tab', issues)
    await waitFor(() => expect(actions()).toHaveLength(1))
    const [cmd, payload] = actions()[0]
    expect(cmd).toBe('connect_local')
    expect(payload.request).toEqual(expect.objectContaining({
      kind: expectedKind,
      target: expectedTarget,
    }))
    expect(payload.request.password).toBeUndefined()
    expect(payload.request.login).toBeUndefined()
    if (expectedKind === 'sign_in') {
      expect(payload.request.manual).toBe(true)
    } else {
      expect(payload.request.accountId).toBe(expectedAccountId)
    }
  })


  it('keeps sign-in controls visible on a sign_in_again account even after an older connected attempt', async () => {
    attempts = [{
      session: 'old-connected', target: 'youtube', existing: 'saved-yt',
      status: 'connected', detail: 'Done.',
      account: { id: 'saved-yt', handle: 'saved_channel', platform: 'youtube' },
    }]
    render(<ConnectSetup existing={existing} />)
    const card = byCard('YouTube · @saved_channel')
    await waitFor(() => expect(ipc.invoke).toHaveBeenCalled())
    expect(card.getByLabelText('Password')).toBeTruthy()
    expect(card.getByRole('button', { name: 'Sign in', exact: true })).toBeTruthy()
    expect(card.getByRole('button', { name: 'Open the tab', exact: true })).toBeTruthy()
  })

  it('re-approves instead of resuming blindly when the user changes marketplaces on a paused run', async () => {
    run = { id: 'run-paused', status: 'paused', detail: 'Paused by user', markets: ['vyro'], attempts: [], links: {} }
    render(<ConnectSetup />)
    await screen.findByRole('button', { name: 'Continue setup', exact: true })
    click('Marketplace sign-in')
    fireEvent.click(screen.getByRole('checkbox', { name: 'Promote.fun' }))
    click('Continue setup')
    await waitFor(() => expect(actions()).toEqual([['connect_local', {
      request: { kind: 'approve', attempts: [], markets: ['vyro', 'promotefun'] },
    }]]))
  })

  it('does not open a duplicate follow_up tab when a link handoff tab is already live', async () => {
    attempts = [{
      session: 'live-link-tab', kind: 'link', target: 'vyro', existing: 'saved-yt',
      status: 'tab_open', detail: 'Finish in tab',
    }]
    run = { id: 'run-dup', status: 'needs_you', detail: 'Finish remaining.', markets: ['vyro'], attempts: [], links: {
      'vyro:saved-yt': {
        market: 'vyro', account: 'saved-yt', handle: 'saved_channel', platform: 'youtube',
        status: 'needs_you', action: 'provider_signin', detail: 'Confirm access',
      },
    } }
    render(<ConnectSetup />)
    const issues = within(await screen.findByRole('list', { name: 'Needs you' }))
    click('Open the tab', issues)
    await act(async () => {})
    expect(actions()).toEqual([])
  })

  it('shows completed marketplace run with no Needs you list', async () => {
    run = { id: 'run-done', status: 'done', detail: 'All connections finished.', markets: ['vyro', 'promote'], attempts: [], links: {
      'vyro:saved-yt': { market: 'vyro', account: 'saved-yt', handle: 'saved_channel', platform: 'youtube', status: 'connected', detail: 'Done.' },
      'promote:saved-yt': { market: 'promote', account: 'saved-yt', handle: 'saved_channel', platform: 'youtube', status: 'connected', detail: 'Done.' },
    } }
    render(<ConnectSetup />)
    expect(await screen.findByText('All connections finished.')).toBeTruthy()
    expect(screen.queryByRole('list', { name: 'Needs you' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Stop setup' })).toBeNull()
  })
})

describe('UX203 desktop secret boundary and real bridge contract', () => {
  it('never leaks password or one-time code into bot_app, storage, or DOM after submission', async () => {
    render(<ConnectSetup />)
    const card = byCard('YouTube')
    enter(card, 'secret_audit')
    click('Connect everything')
    await waitFor(() => expect(actions()).toHaveLength(2))

    cleanup()
    attempts = [{ session: '55555555-2345-4567-89ab-000000000001', target: 'youtube', status: 'code_needed', detail: 'Enter the code.' }]
    render(<ConnectSetup />)
    const challenged = byCard('YouTube')
    await challenged.findByLabelText('One-time code')
    fill(challenged, 'One-time code', code)
    click('Send code', challenged)
    await act(async () => {})

    const botAppCalls = ipc.invoke.mock.calls.filter(([name]) => name === 'bot_app')
    assertNoSecretIn('bot_app IPC calls', JSON.stringify(botAppCalls))
    assertNoSecretIn('localStorage', JSON.stringify(localStorage))
    assertNoSecretIn('sessionStorage', JSON.stringify(sessionStorage))
    assertNoSecretIn('rendered DOM', document.body.innerHTML)
  })

  it('wires ConnectSetup directly to the real fixed Python bridge verbs', async () => {
    const python = process.env.PUBLIKCLIP_BOT_PYTHON
    const botSource = process.env.PUBLIKCLIP_CONNECT_TEST_BOT_SRC ?? '../../connect-tests-bot/autoclip/src'
    expect(python, 'Set PUBLIKCLIP_BOT_PYTHON to the test interpreter').toBeTruthy()
    const home = mkdtempSync(join(tmpdir(), 'publikclip-connect-wire-'))
    try {
      const invokeFixed = (verb: string, args: string[] = []) => JSON.parse(
        execFileSync(python!, ['-m', 'autoclip', 'app', verb, ...args], {
          env: { ...process.env, AUTOCLIP_HOME: home, PYTHONPATH: botSource, PYTHONDONTWRITEBYTECODE: '1' },
          encoding: 'utf8',
          timeout: 60_000,
        }),
      )
      expect(invokeFixed('connect-run-status')).toEqual(expect.objectContaining({ ok: true, run: null, attempts: [] }))
      expect(invokeFixed('connect-run-start')).toEqual(expect.objectContaining({
        ok: true, run: expect.objectContaining({ status: 'awaiting_approval' }),
      }))
      const statusAfterStart = invokeFixed('connect-run-status')
      expect(statusAfterStart).toEqual(expect.objectContaining({
        ok: true, run: expect.objectContaining({ status: 'awaiting_approval' }), attempts: [],
      }))

      ipc.invoke.mockImplementation(async (name: string, payload: { verb?: string; args?: string[] }) => {
        if (name === 'bot_app' && payload.verb?.startsWith('connect-')) {
          return invokeFixed(payload.verb, payload.args ?? [])
        }
        if (name === 'bot_app' && payload.verb === 'status') {
          return { ok: true, accounts: [], bot: { running: false }, llm: null }
        }
        return { ok: true }
      })

      render(<ConnectSetup />)
      expect(await screen.findByRole('button', { name: 'Connect everything', exact: true })).toBeTruthy()
      await waitFor(() => expect(
        ipc.invoke.mock.calls.some(([n, p]) => n === 'bot_app' && p?.verb === 'connect-run-status'),
      ).toBe(true))
    } finally {
      rmSync(home, { recursive: true, force: true })
    }
  }, 60_000)
})
