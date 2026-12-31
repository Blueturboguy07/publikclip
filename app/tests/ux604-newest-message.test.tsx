// @vitest-environment jsdom
import { cleanup, render, screen, within } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ConnectSetup } from '../src/accounts/ConnectSetup'
import { refreshBotApp, refreshOtherComputer } from '../src/accounts/useBotApp'

const ipc = vi.hoisted(() => ({ invoke: vi.fn() }))
vi.mock('@tauri-apps/api/core', async (original) => ({
  ...await original<typeof import('@tauri-apps/api/core')>(),
  invoke: ipc.invoke,
  isTauri: () => true,
}))

const OPEN_STATUSES = ['signing_in', 'code_needed', 'needs_you', 'tab_open'] as const
const CLOSED_STATUSES = ['stopped', 'failed', 'connected'] as const
const MARKETS = ['clipster', 'vyro', 'promote', 'shoot', 'contentrewards'] as const
const PLATFORMS = ['youtube', 'instagram', 'tiktok'] as const

let run: Record<string, unknown> | null
let attempts: Array<Record<string, unknown>>

function isoAt(minuteOffset: number): string {
  const base = Date.parse('2026-12-28T06:00:00.000Z')
  return new Date(base + minuteOffset * 60_000).toISOString().replace('Z', '000+00:00')
}

beforeEach(async () => {
  run = null
  attempts = []
  localStorage.clear()
  sessionStorage.clear()
  vi.stubGlobal('__TAURI_INTERNALS__', {})
  Object.defineProperty(window, '__TAURI_INTERNALS__', { configurable: true, value: {} })
  ipc.invoke.mockReset()
  ipc.invoke.mockImplementation(async (name: string, payload?: { verb?: string }) => {
    if (name === 'bot_app') {
      if (payload?.verb === 'connect-run-status') return { ok: true, run, attempts: [...attempts] }
      if (payload?.verb === 'status') return { ok: true, accounts: [], bot: { running: false }, llm: null, desk: null }
      if (payload?.verb === 'other-computer-status') return { ok: true, configured: false }
    }
    return { ok: true }
  })
  await refreshBotApp()
  await refreshOtherComputer(true)
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  Reflect.deleteProperty(window, '__TAURI_INTERNALS__')
})

describe('UX604 newest message per marketplace row in Needs you', () => {
  it('real example: closed tab at 06:25 and run at 06:41 shows the run message', async () => {
    run = {
      id: 'run-real-ux604',
      status: 'needs_you',
      detail: 'One step needs you.',
      updated_at: '2026-12-28T06:41:00.000000+00:00',
      markets: ['clipster'],
      links: {
        'clipster:tt1': {
          market: 'clipster',
          account: 'tt1',
          handle: 'alpha_tt',
          platform: 'tiktok',
          status: 'needs_you',
          action: 'market_signin',
          detail: 'Sign in to Clipster to continue.',
        },
      },
    }
    attempts = [
      {
        session: '60400000-0000-4000-8000-000000000001',
        kind: 'link',
        target: 'clipster',
        existing: 'tt1',
        status: 'stopped',
        detail: 'The tab closed.',
        updated_at: '2026-12-28T06:25:00.000000+00:00',
      },
    ]

    render(<ConnectSetup />)

    const list = await screen.findByRole('list', { name: 'Needs you' })
    expect(within(list).getByText('Sign in to Clipster to continue.')).toBeTruthy()
    expect(within(list).queryByText('The tab closed.')).toBeNull()
  })

  it('property (fixed seed): open tab always wins, closed tab vs run picks newer updated_at, and no tab shows run message', async () => {
    await fc.assert(
      fc.asyncProperty(
        fc.record({
          market: fc.constantFrom(...MARKETS),
          platform: fc.constantFrom(...PLATFORMS),
          tabMode: fc.oneof(
            fc.constant({ kind: 'none' as const }),
            fc.constantFrom(...OPEN_STATUSES).map((status) => ({ kind: 'open' as const, status })),
            fc.constantFrom(...CLOSED_STATUSES).map((status) => ({ kind: 'closed' as const, status })),
          ),
          tabMin: fc.integer({ min: 0, max: 180 }),
          runMin: fc.integer({ min: 0, max: 180 }),
          seq: fc.integer({ min: 1, max: 9999 }),
        }),
        async ({ market, platform, tabMode, tabMin, runMin, seq }) => {
          const runMsg = `Run message #${seq}`
          const tabMsg = `Tab message #${seq}`
          const acctId = `acct_${seq}`

          run = {
            id: `run-${seq}`,
            status: 'needs_you',
            detail: 'Needs you.',
            updated_at: isoAt(runMin),
            markets: [market],
            links: {
              [`${market}:${acctId}`]: {
                market,
                account: acctId,
                handle: `user_${seq}`,
                platform,
                status: 'needs_you',
                action: 'link',
                detail: runMsg,
              },
            },
          }
          attempts =
            tabMode.kind === 'none'
              ? []
              : [
                  {
                    session: `60400000-0000-4000-8000-${String(seq).padStart(12, '0')}`,
                    kind: 'link',
                    target: market,
                    existing: acctId,
                    status: tabMode.status,
                    detail: tabMsg,
                    updated_at: isoAt(tabMin),
                  },
                ]

          try {
            render(<ConnectSetup />)
            const list = await screen.findByRole('list', { name: 'Needs you' })
            const rowText = within(list).getAllByRole('listitem')[0].querySelector('p')?.textContent ?? ''

            let expected: string
            if (tabMode.kind === 'none') {
              expected = runMsg
            } else if (tabMode.kind === 'open') {
              expected = tabMsg
            } else {
              expected = tabMin < runMin ? runMsg : tabMsg
            }

            expect(rowText).toBe(expected)
          } finally {
            cleanup()
          }
        },
      ),
      { seed: 20261228, numRuns: 45 },
    )
  })
})
