// @vitest-environment jsdom
// OB9: First start desk_read polling while bot_preparing, instant reread on account connect/change/removal
// (including when a read is already running), single read on unchanged start, and non-retrying real errors.
// Written strictly from docs/INVARIANTS.md OB9 using fake timers.
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
// @ts-expect-error plain JavaScript shared with browser check
import { installFake } from './fake.js'
import { dialog, rowOf, tab, text, withAccounts } from './kit'

const deskCalls = (fake: any) => fake.other.filter((c: any) => c.cmd === 'desk_read')

async function flush() {
  for (let i = 0; i < 8; i++) {
    await act(async () => {
      await Promise.resolve()
    })
  }
}

async function advance(ms: number) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
  await flush()
}

function ipcDelay<T>(value: T, ms = 10): Promise<T> {
  return new Promise(resolve => {
    window.setTimeout(() => resolve(value), ms)
  })
}

async function click(el: Element) {
  await act(async () => {
    fireEvent.click(el)
  })
  await flush()
}

async function openWithFakeTimers(init: object = {}, prepare?: (fake: any) => void) {
  cleanup()
  localStorage.clear()
  sessionStorage.clear()
  vi.resetModules()
  const fake = installFake(window, init)
  prepare?.(fake)
  const App = (await import('../../src/App')).default
  render(<App />)
  await flush()
  return { fake }
}

function makeDeskStatus() {
  return {
    time: new Date().toISOString(),
    accounts: [
      { id: 'acc1', platform: 'youtube', handle: 'zz_ob9_yt', state: 'connected', views: 1200, posts_today: 1 }
    ]
  }
}

beforeEach(() => {
  vi.useFakeTimers()
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

describe('OB9 First start desk_read preparing, instant account refresh, single start read, and real failure', () => {
  it('OB9-1 desk_read answers bot_preparing several times then no_accounts: Home tab appears with no click, no error text in between, reads ~5s apart, stops after no_accounts', async () => {
    const queue = [
      { ok: false, error: 'bot_preparing', message: 'Setting up the bot.' },
      { ok: false, error: 'bot_preparing', message: 'Setting up the bot.' },
      { ok: false, error: 'bot_preparing', message: 'Setting up the bot.' },
      { ok: false, error: 'no_accounts', message: 'Connect an account to start.' }
    ]
    const { fake } = await openWithFakeTimers(
      { accounts: [], setup: { has_gemini_key: true, onboarded: true } },
      f => {
        f.answers.desk_read = () => ipcDelay(queue.shift() ?? { ok: false, error: 'no_accounts', message: 'Connect an account to start.' })
      }
    )

    // Let initial IPC (10ms) settle -> read #1 returned bot_preparing
    await advance(20)
    expect(deskCalls(fake)).toHaveLength(1)
    expect(tab('Home')).toBeNull()
    expect(text()).not.toMatch(/setting up the bot|could not be read|read again/i)

    // Just before 5s: no second read yet
    await advance(4900)
    expect(deskCalls(fake)).toHaveLength(1)

    // At ~5s: read #2 starts (reading=true commits), then IPC settles (10ms -> reading=false commits)
    await advance(100)
    await advance(20)
    expect(deskCalls(fake)).toHaveLength(2)
    expect(tab('Home')).toBeNull()
    expect(text()).not.toMatch(/setting up the bot|could not be read|read again/i)

    // At ~10s: read #3 starts then settles
    await advance(5000)
    await advance(20)
    expect(deskCalls(fake)).toHaveLength(3)
    expect(tab('Home')).toBeNull()
    expect(text()).not.toMatch(/setting up the bot|could not be read|read again/i)

    // At ~15s: read #4 returns no_accounts -> Home tab appears with zero clicks
    await advance(5000)
    await advance(20)
    expect(deskCalls(fake)).toHaveLength(4)
    expect(tab('Home')).toBeTruthy()
    expect(text()).not.toMatch(/could not be read|read again/i)

    // Further 5s ticks must NOT poll again after no_accounts
    await advance(60_000)
    expect(deskCalls(fake)).toHaveLength(4)
  })

  it('OB9-2 desk_read answers bot_preparing several times then ok: Home tab appears with no click, no error in between, 5s polling stops after ok', async () => {
    const queue = [
      { ok: false, error: 'bot_preparing', message: 'Setting up the bot.' },
      { ok: false, error: 'bot_preparing', message: 'Setting up the bot.' },
      { ok: true, source: 'local', status: makeDeskStatus() }
    ]
    const { fake } = await openWithFakeTimers(
      { setup: { has_gemini_key: true, onboarded: true } },
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ob9_yt', state: 'connected' }])(f)
        f.answers.desk_read = () => ipcDelay(queue.shift() ?? { ok: true, source: 'local', status: makeDeskStatus() })
      }
    )

    // Read #1 -> bot_preparing
    await advance(20)
    expect(deskCalls(fake)).toHaveLength(1)
    expect(tab('Home')).toBeNull()
    expect(text()).not.toMatch(/setting up the bot|could not be read|read again/i)

    // At ~5s: read #2 starts then settles -> bot_preparing
    await advance(5000)
    await advance(20)
    expect(deskCalls(fake)).toHaveLength(2)
    expect(tab('Home')).toBeNull()
    expect(text()).not.toMatch(/setting up the bot|could not be read|read again/i)

    // At ~10s: read #3 starts then settles -> ok -> Home tab appears with no click
    await advance(5000)
    await advance(20)
    expect(deskCalls(fake)).toHaveLength(3)
    expect(tab('Home')).toBeTruthy()
    expect(text()).not.toMatch(/could not be read|read again/i)

    // 5s polling stops after ok (advance 60s, well under 3-min regular reread)
    await advance(60_000)
    expect(deskCalls(fake)).toHaveLength(3)
  })

  it('OB9-3 connecting an account (including while a desk_read is in flight), changing state, and removing each trigger a fresh desk_read at once', async () => {
    let holdNextRead = false
    let releaseRead: ((val: any) => void) | null = null

    const { fake } = await openWithFakeTimers(
      { setup: { has_gemini_key: true, onboarded: true } },
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ob9_first', state: 'connected' }])(f)
        f.answers.desk_read = () => {
          if (holdNextRead) {
            holdNextRead = false
            return new Promise(resolve => { releaseRead = resolve })
          }
          return { ok: true, source: 'local', status: makeDeskStatus() }
        }
      }
    )

    // Initial read completed once; switch to Home tab
    expect(deskCalls(fake)).toHaveLength(1)
    await click(tab('Home')!)

    // --- Part A: Connect while a desk_read is ALREADY running in flight ---
    holdNextRead = true
    await advance(3 * 60_000)
    expect(deskCalls(fake)).toHaveLength(2)
    expect(releaseRead).toBeTruthy()

    // While read #2 is still running, connect a brand-new Instagram account
    fake.signinHandle = 'zz_ob9_second'
    await click(screen.getByRole('button', { name: /connect account/i }))
    await click(within(dialog()!).getByRole('button', { name: /instagram/i }))
    await advance(2000)
    expect(fake.state.accounts).toHaveLength(2)

    // Still 2 reads while read #2 is in flight; once read #2 finishes, read #3 MUST run immediately
    expect(deskCalls(fake)).toHaveLength(2)
    await act(async () => {
      releaseRead!({ ok: true, source: 'local', status: makeDeskStatus() })
      releaseRead = null
    })
    await flush()
    expect(deskCalls(fake)).toHaveLength(3)

    // Close connect dialog
    const doneBtn = within(dialog()!).queryByRole('button', { name: /^done$/i })
    if (doneBtn) await click(doneBtn)

    // --- Part B: State change (Pause account -> connected to paused) triggers immediate desk_read ---
    const firstId = fake.state.accounts[0].id
    const beforePause = deskCalls(fake).length
    await click(within(rowOf(firstId)).getByRole('button', { name: /more/i }))
    await click(screen.getByRole('menuitem', { name: /^pause$/i }))
    expect(deskCalls(fake)).toHaveLength(beforePause + 1)

    // --- Part C: Removal (Disconnect account) triggers immediate desk_read ---
    const beforeRemove = deskCalls(fake).length
    await click(within(rowOf(firstId)).getByRole('button', { name: /more/i }))
    await click(screen.getByRole('menuitem', { name: /^disconnect$/i }))
    await click(within(dialog()!).getByRole('button', { name: /^disconnect$/i }))
    expect(deskCalls(fake)).toHaveLength(beforeRemove + 1)
  })

  it('OB9-4 a start with unchanged accounts reads the overview once, not twice', async () => {
    const { fake } = await openWithFakeTimers(
      { setup: { has_gemini_key: true, onboarded: true } },
      f => {
        withAccounts([
          { platform: 'youtube', handle: 'zz_ob9_steady_1', state: 'connected' },
          { platform: 'instagram', handle: 'zz_ob9_steady_2', state: 'connected' }
        ])(f)
      }
    )

    expect(deskCalls(fake)).toHaveLength(1)
    await advance(15_000)
    expect(deskCalls(fake)).toHaveLength(1)
  })

  it('OB9-5 a real desk_read failure shows its message and is NOT asked again every 5 seconds', async () => {
    const errMsg = 'Made-up desk failure: bridge binary crashed'
    const { fake } = await openWithFakeTimers(
      { setup: { has_gemini_key: true, onboarded: true } },
      f => {
        localStorage.setItem('desk.readable', '1')
        f.answers.desk_read = () => ({ ok: false, error: 'bot_broken', message: errMsg })
      }
    )

    expect(deskCalls(fake)).toHaveLength(1)
    await click(tab('Home')!)

    // Error message is shown to the user
    expect(text()).toContain(errMsg)

    // Advance 30s (6 x 5s): must NOT retry every 5s
    await advance(30_000)
    expect(deskCalls(fake)).toHaveLength(1)
  })
})
