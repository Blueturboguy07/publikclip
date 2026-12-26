// @vitest-environment jsdom
import { act, cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/api', async o => ({ ...(await o<object>()), api: (await import('./fakes')).fakeApi }))
vi.mock('../src/desk/source', async () => {
  const f = await import('./fakes')
  return { readDesk: () => f.bot.read(), openLink: (u: string) => f.bot.open(u) }
})
vi.mock('@tauri-apps/api/event', () => ({ listen: async () => () => {} }))
vi.mock('@tauri-apps/api/window', () => ({ getCurrentWindow: () => ({ onDragDropEvent: async () => () => {}, listen: async () => () => {} }) }))
vi.mock('@tauri-apps/api/webview', () => ({ getCurrentWebview: () => ({ onDragDropEvent: async () => () => {} }) }))

import * as fc from 'fast-check'
import App from '../src/App'
import { wasReadable } from '../src/desk/useDesk'
import { bot, changes, failed, ok, resetFakes } from './fakes'
import { show } from './harness'
import { world } from './world'

beforeEach(() => { resetFakes(); localStorage.clear() })
afterEach(cleanup)

const settle = () => act(async () => { await new Promise(r => setTimeout(r, 100)) })
const onHome = () => screen.queryByRole('button', { name: 'Home' })?.getAttribute('aria-current') === 'page'
/** one run of the app in which the bot was read, or the read ended in this error */
type End = 'ok' | 'read_failed' | 'gh_missing' | 'signed_out' | 'no_access' | 'app'
const lastRun = async (answer: End) => {
  bot.read.mockResolvedValue(answer === 'ok' ? ok(world()) : { ok: false, error: answer, message: 'Made-up: no' })
  show('home')
  await settle()
  cleanup()
}
const start = async () => { render(<App />); await settle() }

describe('BR1', () => {
  // ruled 2026-12-24: Home opens if and only if this computer has read the bot successfully at least once
  it('BR1 remembered exactly when some earlier read worked, for any history', async () => {
    const end = fc.constantFrom<End>('ok', 'read_failed', 'gh_missing', 'signed_out', 'no_access', 'app')
    await fc.assert(fc.asyncProperty(fc.array(end, { minLength: 1, maxLength: 4 }), async history => {
      localStorage.clear()
      for (const e of history) await lastRun(e)
      expect(wasReadable()).toBe(history.includes('ok'))
    }), { seed: 20261224, numRuns: 30 })
  }, 90_000)
  it('BR1 opens Home when the last read worked', async () => {
    await lastRun('ok')
    bot.read.mockReturnValue(new Promise(() => {}))
    await start()
    expect(onHome()).toBe(true)
  })
  it('BR1 opens Studio when this computer never read the bot', async () => {
    bot.read.mockReturnValue(new Promise(() => {}))
    await start()
    expect(onHome()).toBe(false)
  })
  it.each(['read_failed', 'gh_missing', 'signed_out', 'no_access'] as const)('BR1 opens Home after a success followed by %s', async end => {
    await lastRun('ok')
    await lastRun(end)
    bot.read.mockReturnValue(new Promise(() => {}))
    await start()
    expect(onHome()).toBe(true)
  })
  it('BR1 never opens Home when no read ever worked', async () => {
    await lastRun('read_failed')
    await lastRun('signed_out')
    bot.read.mockReturnValue(new Promise(() => {}))
    await start()
    expect(onHome()).toBe(false)
  })
  it('BR1 a read that ends later does not move the person', async () => {
    let done!: () => void
    bot.read.mockReturnValue(new Promise(res => { done = () => res(ok(world())) }))
    await start()
    expect(onHome()).toBe(false)
    done()
    await settle()
    expect(onHome()).toBe(false)
  })
  it('BR1 a later failed read does not move the person off Home', async () => {
    await lastRun('ok')
    bot.read.mockResolvedValue(failed('Made-up: gone'))
    await start()
    expect(onHome()).toBe(true)
  })
})

// ruled 2026-12-24: a freshly started app whose read fails shows the last good data, saved on disk, with its age
describe('BR1 after a restart', () => {
  const run = async (approved: number | null) => {
    const s = world()
    s.money = { approved_net_usd: approved }
    s.time = new Date(Date.now() - 90 * 60_000).toISOString()
    bot.read.mockResolvedValue(approved === null ? failed('Made-up: the line is down') : ok(s))
    show('home')
    await settle()
    cleanup()
  }
  const shown = () => screen.queryByText('Approved', { selector: 'dt' })?.parentElement!.textContent!.slice('Approved'.length) ?? null
  const restartOffline = async () => {
    bot.read.mockResolvedValue(failed('Made-up: the line is down'))
    await start()
  }

  it('BR1 the first read fails: the figures of the last good read are there, with their age', async () => {
    await run(41.25)
    await restartOffline()
    expect(onHome()).toBe(true)
    expect(shown()).toBe('$41.25')
    expect(document.body.textContent).toContain('1 h ago')
  })
  it('BR1 OS2 while the first read still runs, the saved figures are there at once, with their age and "Reading"', async () => {
    await run(41.25)
    bot.read.mockReturnValue(new Promise(() => {}))
    await start()
    expect(onHome()).toBe(true)
    expect(shown()).toBe('$41.25')
    expect(document.body.textContent).toContain('1 h ago')
    expect(document.body.textContent).toContain('Reading')
    expect(document.body.textContent).not.toContain('Nothing right now')
  })
  it('BR1 what is shown offline is the last good read, for any history, and nothing when there was none', async () => {
    const end = fc.oneof(fc.constant(null), fc.integer({ min: 1, max: 99_999 }).map(c => c / 100))
    await fc.assert(fc.asyncProperty(fc.array(end, { maxLength: 3 }), async history => {
      localStorage.clear()
      for (const e of history) await run(e)
      await restartOffline()
      const last = history.filter(e => e !== null).at(-1)
      if (last === undefined) expect(shown()).toBeNull()
      else expect(shown()).toBe(new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(last))
      cleanup()
    }), { seed: 20261224, numRuns: 20 })
  }, 90_000)
})

describe('OS1 navigation', () => {
  it('OS1 walking through the screens changes nothing', async () => {
    await lastRun('ok')
    bot.read.mockResolvedValue(ok(world()))
    await start()
    const user = userEvent.setup()
    for (const name of ['Clips', 'Campaigns', 'Research', 'Home']) {
      await user.click(screen.getByRole('button', { name }))
      await settle()
      expect(screen.getByRole('button', { name }).getAttribute('aria-current')).toBe('page')
    }
    expect(changes()).toEqual([])
  })
})
