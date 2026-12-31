// @vitest-environment jsdom
// R1, R4, RE1 to RE5: Research screen empty/disconnected state (R1),
// unreadable research list ("Results could not be loaded.", no "add-on"/"unknown", R4),
// honest unknown counts (never shown as 0), and slow/error handling.
import { act, cleanup, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  deferred,
  dialog,
  goTab,
  installUxBBridge,
  makeBaseDesk,
  open,
  settle,
  text,
  withAccounts
} from './ux-b-kit'

afterEach(cleanup)

describe('Research screen R1, R4, and RE rules', () => {
  it('R1 shows one Connect account prompt on Research when no account is connected', async () => {
    const { user } = await open({ accounts: [], desk: null, remote: null }, fake => {
      installUxBBridge(fake)
    })
    await goTab(user, 'Research')
    await settle(60)
    expect(screen.getByRole('button', { name: /connect account/i })).toBeTruthy()
  })

  it('R4 shows "Results could not be loaded." when research results fail to load, never an empty list or "add-on"/"unknown"', async () => {
    const { user } = await open({}, fake => {
      withAccounts([{ id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }])(fake)
      fake.state.desk = makeBaseDesk({ learned: null, references: null })
      installUxBBridge(fake)
      fake.answers['research_tool'] = () => ({ ok: false, error: 'Results could not be loaded.' })
    })
    await goTab(user, 'Research')
    await settle(60)
    const body = text()
    expect(body).toContain('Results could not be loaded.')
    expect(body).not.toMatch(/\badd-on\b|\bunknown\b/i)
  })

  it('handles a slow research_tool response arriving after switching away from Research without crashing', async () => {
    const gate = deferred<any>()
    const { user } = await open({}, fake => {
      withAccounts([{ id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }])(fake)
      fake.state.desk = makeBaseDesk()
      installUxBBridge(fake)
      fake.answers['research_tool'] = () => gate.promise
    })
    await goTab(user, 'Research')
    await settle(20)
    await goTab(user, 'Home')
    await act(async () => {
      gate.resolve({ ok: false, error: 'Timed out.' })
    })
    await settle(40)
    expect(dialog()).toBeNull()
  })
})
