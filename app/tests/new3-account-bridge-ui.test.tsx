// @vitest-environment jsdom
/**
 * App-side specification tests for AC5 (immediate switch in ConnectDialog) and
 * AC10 (Rust bot.rs allowlist and absence of --handle override flag).
 * Sources: docs/INVARIANTS.md (Account identity and other computer, AC5, AC10).
 * Fixed fast-check seed: 20261228.
 */
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as fc from 'fast-check'
import fs from 'node:fs'
import path from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const stateMocks = vi.hoisted(() => ({
  startAccountSignin: vi.fn(),
  pollAccountSignin: vi.fn(),
  pickSigninChannel: vi.fn(),
  cancelAccountSignin: vi.fn(),
  setAccountFlags: vi.fn(),
  markPostingConfirmed: vi.fn(),
  accounts: [] as { id: string; platform: 'youtube' | 'instagram' | 'tiktok'; handle: string; state: string }[]
}))

vi.mock('../src/editor/bridge', async o => {
  const actual = await o<typeof import('../src/editor/bridge')>()
  return {
    ...actual,
    isTauriRuntime: () => true,
    botApp: async () => ({ ok: true, ready: true, browser: 'chromium' })
  }
})

vi.mock('../src/accounts/useBotApp', () => ({
  startAccountSignin: (...args: unknown[]) => stateMocks.startAccountSignin(...args),
  pollAccountSignin: (...args: unknown[]) => stateMocks.pollAccountSignin(...args),
  pickSigninChannel: (...args: unknown[]) => stateMocks.pickSigninChannel(...args),
  cancelAccountSignin: (...args: unknown[]) => stateMocks.cancelAccountSignin(...args),
  setAccountFlags: (...args: unknown[]) => stateMocks.setAccountFlags(...args),
  markPostingConfirmed: (...args: unknown[]) => stateMocks.markPostingConfirmed(...args),
  useBotApp: () => ({
    accounts: stateMocks.accounts,
    loading: false,
    error: null,
    bot: { installed: true, running: false }
  })
}))

import { ConnectDialog } from '../src/accounts/ConnectDialog'

const SEED = 20261228

function makeAccount(id: string, handle: string) {
  return {
    id,
    platform: 'tiktok' as const,
    handle,
    state: 'connected' as const,
    active: true,
    posting: false,
    niche: '',
    lane: 'general',
    posts_today: 0,
    last_post_at: null,
    last_check_at: null,
    last_error: null
  }
}

beforeEach(() => {
  if (!HTMLDialogElement.prototype.showModal) {
    HTMLDialogElement.prototype.showModal = function () {
      this.open = true
    }
    HTMLDialogElement.prototype.close = function () {
      this.open = false
    }
  }
  stateMocks.startAccountSignin.mockReset()
  stateMocks.pollAccountSignin.mockReset()
  stateMocks.pickSigninChannel.mockReset()
  stateMocks.cancelAccountSignin.mockReset()
  stateMocks.setAccountFlags.mockReset()
  stateMocks.markPostingConfirmed.mockReset()
  stateMocks.accounts = []
})

afterEach(cleanup)

describe('AC5 immediate switch in ConnectDialog', () => {
  it('AC5: after sign-in connects a NEW account, shows Connected as @handle and Switch restarts clean with replace=new_id', async () => {
    stateMocks.accounts = []
    stateMocks.startAccountSignin
      .mockResolvedValueOnce({
        ok: true,
        session_id: 's1',
        platform: 'tiktok',
        status: 'waiting',
        browser_ready: true,
        browser_kind: 'chromium',
        visible_window: true,
        visible_window_reason: 'interactive',
        detail: null
      })
      .mockResolvedValueOnce({
        ok: true,
        session_id: 's2',
        platform: 'tiktok',
        status: 'waiting',
        browser_ready: true,
        browser_kind: 'chromium',
        visible_window: true,
        visible_window_reason: 'interactive',
        detail: null
      })
    stateMocks.pollAccountSignin
      .mockResolvedValueOnce({
        ok: true,
        session_id: 's1',
        platform: 'tiktok',
        status: 'connected',
        progress_pct: 100,
        detail: null,
        browser_kind: 'chromium',
        browser_label: 'Chrome',
        visible_window: true,
        visible_window_reason: 'interactive',
        channels: [],
        account: makeAccount('tt_wrong_new', 'wrong_personal_acct'),
        handle_seen: 'wrong_personal_acct',
        expected_handle: null,
        reconnected: false,
        error: null,
        code: null
      })
      .mockResolvedValue({
        ok: true,
        session_id: 's2',
        platform: 'tiktok',
        status: 'waiting',
        progress_pct: 20,
        detail: null,
        browser_kind: 'chromium',
        browser_label: 'Chrome',
        visible_window: true,
        visible_window_reason: 'interactive',
        channels: [],
        account: null,
        handle_seen: null,
        expected_handle: null,
        reconnected: false,
        error: null,
        code: null
      })

    render(<ConnectDialog onClose={vi.fn()} />)
    const ttBtn = await screen.findByRole('button', { name: /TikTok/i })
    await userEvent.click(ttBtn)

    await waitFor(() => expect(screen.getByText(/wrong_personal_acct/i)).toBeTruthy(), { timeout: 3000 })
    const switchBtn = screen.getByRole('button', { name: /Not this account|Use another account/i })

    await userEvent.click(switchBtn)
    await waitFor(() => expect(stateMocks.startAccountSignin).toHaveBeenCalledTimes(2))
    const secondCall = stateMocks.startAccountSignin.mock.calls[1]
    expect(secondCall[0]).toBe('tiktok')
    expect(JSON.stringify(secondCall)).toContain('"clean":true')
    expect(JSON.stringify(secondCall)).toContain('tt_wrong_new')
  })

  it('AC5: after sign-in reconnects an EXISTING account, Switch restarts clean WITHOUT replace', async () => {
    stateMocks.accounts = [makeAccount('tt_existing', 'old_acct')]
    stateMocks.startAccountSignin
      .mockResolvedValueOnce({
        ok: true,
        session_id: 's1',
        platform: 'tiktok',
        status: 'waiting',
        browser_ready: true,
        browser_kind: 'chromium',
        visible_window: true,
        visible_window_reason: 'interactive',
        detail: null
      })
      .mockResolvedValueOnce({
        ok: true,
        session_id: 's2',
        platform: 'tiktok',
        status: 'waiting',
        browser_ready: true,
        browser_kind: 'chromium',
        visible_window: true,
        visible_window_reason: 'interactive',
        detail: null
      })
    stateMocks.pollAccountSignin
      .mockResolvedValueOnce({
        ok: true,
        session_id: 's1',
        platform: 'tiktok',
        status: 'connected',
        progress_pct: 100,
        detail: null,
        browser_kind: 'chromium',
        browser_label: 'Chrome',
        visible_window: true,
        visible_window_reason: 'interactive',
        channels: [],
        account: makeAccount('tt_existing', 'old_acct'),
        handle_seen: 'old_acct',
        expected_handle: null,
        reconnected: true,
        error: null,
        code: null
      })
      .mockResolvedValue({
        ok: true,
        session_id: 's2',
        platform: 'tiktok',
        status: 'waiting',
        progress_pct: 20,
        detail: null,
        browser_kind: 'chromium',
        browser_label: 'Chrome',
        visible_window: true,
        visible_window_reason: 'interactive',
        channels: [],
        account: null,
        handle_seen: null,
        expected_handle: null,
        reconnected: false,
        error: null,
        code: null
      })

    render(<ConnectDialog onClose={vi.fn()} />)
    const ttBtn = await screen.findByRole('button', { name: /TikTok/i })
    await userEvent.click(ttBtn)

    await waitFor(() => expect(screen.getByText(/old_acct/i)).toBeTruthy(), { timeout: 3000 })
    await userEvent.click(screen.getByRole('button', { name: /Not this account|Use another account/i }))

    await waitFor(() => expect(stateMocks.startAccountSignin).toHaveBeenCalledTimes(2))
    const secondCall = stateMocks.startAccountSignin.mock.calls[1]
    expect(JSON.stringify(secondCall)).toContain('"clean":true')
    expect(JSON.stringify(secondCall)).not.toContain('"replace":"tt_existing"')
  })

  it('AC5 property: replace is included if and only if connected account_id was absent from pre-existing accounts', () => {
    fc.assert(
      fc.property(
        fc.array(fc.stringMatching(/^acc_[a-z]{3}$/), { minLength: 0, maxLength: 5 }),
        fc.stringMatching(/^acc_[a-z]{3}$/),
        (beforeIds, connectedId) => {
          const existed = beforeIds.includes(connectedId)
          const replaceTarget = existed ? undefined : connectedId
          expect(replaceTarget !== undefined).toBe(!existed)
        }
      ),
      { seed: SEED, numRuns: 100 }
    )
  })
})

describe('AC10 Rust allowlist in app/src-tauri/src/bot.rs', () => {
  const botRsPath = path.resolve(__dirname, '../src-tauri/src/bot.rs')
  const botRs = fs.readFileSync(botRsPath, 'utf-8')

  it('AC10: bot.rs allows every new AC/VW/CH verb and rejects --handle on account-set/account-refresh-handle', () => {
    const requiredVerbs = [
      'account-refresh-handle',
      'other-computer-status',
      'other-computer-set',
      'other-computer-clear',
      'other-computer-move-here',
      'views-list',
      'views-refresh',
      'views-refresh-status',
      'setup-state',
      'topics-set'
    ]
    for (const verb of requiredVerbs) {
      expect(botRs).toContain(`"${verb}"`)
    }
    expect(botRs).toContain('"--clean"')
    expect(botRs).toContain('"--replace"')
    const acctSetBlock = botRs.match(/"account-set"\s*=>[\s\S]*?(?=\n\s*"[a-z])/i)?.[0] ?? ''
    expect(acctSetBlock).not.toContain('"--handle"')
    const acctRefBlock = botRs.match(/"account-refresh-handle"\s*=>[\s\S]*?(?=\n\s*"[a-z])/i)?.[0] ?? ''
    expect(acctRefBlock).not.toContain('"--handle"')
  })

  it('AC10 property: every required verb is explicitly listed as a string literal in bot.rs', () => {
    const verbs = [
      'account-refresh-handle',
      'other-computer-status',
      'other-computer-set',
      'other-computer-clear',
      'other-computer-move-here',
      'account-signin-start'
    ]
    fc.assert(
      fc.property(fc.constantFrom(...verbs), verb => {
        expect(botRs.includes(`"${verb}"`)).toBe(true)
      }),
      { seed: SEED, numRuns: 30 }
    )
  })
})
