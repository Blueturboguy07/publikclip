// @vitest-environment jsdom
// AU7: Other screens (Clips, Campaigns, Appeals, Research, Studio, Views) use the same words
// as Home for this computer's own bot ('Running', 'Paused', 'Stopped'), with a lit light only
// while it runs. When the reading comes from another computer's bot they still show
// 'Bot reported <age>'. Expected texts are written by hand, never computed with product code.
import { cleanup } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { goTo } from './au/kit'
import { NO_BOT, header, home, installUxBridge, press, tab, withAccounts } from './ux-kit'

afterEach(cleanup)

type ScreenTab = 'Home' | 'Clips' | 'Campaigns' | 'Appeals' | 'Research' | 'Studio' | 'Views'
type LedState = 'on' | 'off' | 'err' | 'none'
type HeaderStatus = { words: string; light: LedState }

const OTHER_SCREENS: readonly ScreenTab[] = ['Clips', 'Campaigns', 'Appeals', 'Research', 'Studio', 'Views']
const SHELL_SCREENS: readonly ScreenTab[] = ['Clips', 'Campaigns', 'Appeals', 'Research', 'Views']

// Offset by 10s past the whole minute so floor(ageMinutes) stays stable during a test run.
const minutesAgo = (min: number) => new Date(Date.now() - min * 60_000 - 10_000).toISOString()

const localDoc = (more: Record<string, unknown> = {}) => ({
  time: new Date().toISOString(),
  paused: false,
  blocks: [],
  muted: [],
  posts: [],
  recent_posts: [],
  post_plan: [],
  accounts: [],
  ...more
})

const remoteDoc = (ageMin: number, alive: boolean) => ({
  time: minutesAgo(ageMin),
  loop: { alive },
  paused: false,
  blocks: [],
  muted: [],
  posts: [],
  recent_posts: [],
  post_plan: [],
  accounts: []
})

function statusWords(el: HTMLElement): string {
  const clone = el.cloneNode(true) as HTMLElement
  for (const btn of clone.querySelectorAll('button')) btn.remove()
  return (clone.textContent ?? '').replace(/\s+/g, ' ').trim()
}

function ledState(led: Element | null): LedState {
  if (!led) return 'none'
  if (led.classList.contains('led-on')) return 'on'
  if (led.classList.contains('led-err')) return 'err'
  if (led.classList.contains('led-off')) return 'off'
  return 'none'
}

function headerStatuses(): HeaderStatus[] {
  const h = header()
  if (!h) return []
  return [...h.querySelectorAll<HTMLElement>('[role="status"]')].map(el => ({
    words: statusWords(el),
    light: ledState(el.querySelector('.led'))
  }))
}

async function visit(user: Awaited<ReturnType<typeof home>>['user'], screenName: ScreenTab) {
  await goTo(user, screenName)
  expect(tab(screenName)?.getAttribute('aria-current')).toBe('page')
}

describe('AU7 own bot on this computer matches Home on every other screen', () => {
  it('stopped own bot shows "Stopped" with unlit light on Clips, Campaigns, Appeals, Research, Studio, and Views, matching Home', async () => {
    // Reproduces the real fault: bot stopped on this Mac with a fresh local status file.
    const { user } = await home(
      {
        bot: { installed: true, running: false, pid: null, posting_on: false, paused_by_hand: false },
        desk: localDoc(),
        remote: null
      },
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_au7_stopped', state: 'connected', posting: false }])(f)
        installUxBridge(f)
      }
    )

    const expected: HeaderStatus[] = [{ words: 'Stopped', light: 'off' }]
    const homeStatus = headerStatuses()
    expect(homeStatus).toEqual(expected)

    for (const screenName of OTHER_SCREENS) {
      await visit(user, screenName)
      const got = headerStatuses()
      expect(got, `${screenName} should match Home for a stopped own bot`).toEqual(homeStatus)
      expect(got, `${screenName} should show "Stopped" with an unlit light`).toEqual(expected)
      expect(header()!.textContent).not.toContain('Bot reported')
      expect(header()!.querySelector('.led-on')).toBeNull()
    }
  })

  it('running own bot shows "Running" with lit light on Clips, Campaigns, Appeals, Research, Studio, and Views, matching Home', async () => {
    const { user } = await home(
      {
        bot: { installed: true, running: true, pid: 4242, posting_on: true, paused_by_hand: false },
        desk: localDoc({ loop: { alive: true } }),
        remote: null
      },
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_au7_running', state: 'connected', posting: true }])(f)
        installUxBridge(f)
      }
    )

    const expected: HeaderStatus[] = [{ words: 'Running', light: 'on' }]
    const homeStatus = headerStatuses()
    expect(homeStatus).toEqual(expected)

    for (const screenName of OTHER_SCREENS) {
      await visit(user, screenName)
      const got = headerStatuses()
      expect(got, `${screenName} should match Home for a running own bot`).toEqual(homeStatus)
      expect(got, `${screenName} should show "Running" with a lit light`).toEqual(expected)
      expect(header()!.textContent).not.toContain('Bot reported')
    }
  })

  it('paused-by-hand own bot shows "Paused" with unlit light on Clips, Campaigns, Appeals, Research, Studio, and Views, matching Home', async () => {
    const { user } = await home(
      {
        bot: { installed: true, running: true, pid: 4242, posting_on: true, paused_by_hand: true },
        desk: localDoc({ loop: { alive: true }, paused: false }),
        remote: null
      },
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_au7_paused', state: 'connected', posting: true }])(f)
        installUxBridge(f)
      }
    )

    const expected: HeaderStatus[] = [{ words: 'Paused', light: 'off' }]
    const homeStatus = headerStatuses()
    expect(homeStatus).toEqual(expected)

    for (const screenName of OTHER_SCREENS) {
      await visit(user, screenName)
      const got = headerStatuses()
      expect(got, `${screenName} should match Home for a paused-by-hand own bot`).toEqual(homeStatus)
      expect(got, `${screenName} should show "Paused" with an unlit light`).toEqual(expected)
      expect(header()!.textContent).not.toContain('Bot reported')
      expect(header()!.querySelector('.led-on')).toBeNull()
    }
  })

  it('unknown own bot state (running = null) shows "Unknown" with unlit light on Clips, Campaigns, Appeals, Research, Studio, and Views, matching Home', async () => {
    const { user } = await home(
      {
        bot: { installed: true, running: null, pid: null, posting_on: false, paused_by_hand: false },
        desk: localDoc(),
        remote: null
      },
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_au7_unknown', state: 'connected', posting: false }])(f)
        installUxBridge(f)
      }
    )

    const expected: HeaderStatus[] = [{ words: 'Unknown', light: 'off' }]
    const homeStatus = headerStatuses()
    expect(homeStatus).toEqual(expected)

    for (const screenName of OTHER_SCREENS) {
      await visit(user, screenName)
      const got = headerStatuses()
      expect(got, `${screenName} should match Home when own bot state is unknown`).toEqual(homeStatus)
      expect(got, `${screenName} should show "Unknown" with an unlit light`).toEqual(expected)
      expect(header()!.textContent).not.toContain('Bot reported')
      expect(header()!.querySelector('.led-on')).toBeNull()
    }
  })
})

describe('AU7 another computer bot only', () => {
  it('fresh remote bot shows "Bot reported 5 min ago" with lit light on Home, Clips, Campaigns, Appeals, Research, and Views', async () => {
    const { user } = await home(
      { bot: NO_BOT, remote: remoteDoc(5, true) },
      f => installUxBridge(f)
    )

    const expected: HeaderStatus[] = [{ words: 'Bot reported 5 min ago', light: 'on' }]
    const homeStatus = headerStatuses()
    expect(homeStatus).toEqual(expected)

    for (const screenName of SHELL_SCREENS) {
      await visit(user, screenName)
      expect(headerStatuses(), `${screenName} should keep "Bot reported 5 min ago" with lit light`).toEqual(expected)
    }
  })

  it('stale remote bot shows "Bot reported 45 min ago" with error light on Home, Clips, Campaigns, Appeals, Research, and Views', async () => {
    const { user } = await home(
      { bot: NO_BOT, remote: remoteDoc(45, true) },
      f => installUxBridge(f)
    )

    const expected: HeaderStatus[] = [{ words: 'Bot reported 45 min ago', light: 'err' }]
    const homeStatus = headerStatuses()
    expect(homeStatus).toEqual(expected)

    for (const screenName of SHELL_SCREENS) {
      await visit(user, screenName)
      expect(headerStatuses(), `${screenName} should keep "Bot reported 45 min ago" with error light`).toEqual(expected)
      expect(header()!.querySelector('.led-on')).toBeNull()
    }
  })

  it('not-running remote bot shows "Bot reported 5 min ago" with error light on Home, Clips, Campaigns, Appeals, Research, and Views', async () => {
    const { user } = await home(
      { bot: NO_BOT, remote: remoteDoc(5, false) },
      f => installUxBridge(f)
    )

    const expected: HeaderStatus[] = [{ words: 'Bot reported 5 min ago', light: 'err' }]
    const homeStatus = headerStatuses()
    expect(homeStatus).toEqual(expected)

    for (const screenName of SHELL_SCREENS) {
      await visit(user, screenName)
      expect(headerStatuses(), `${screenName} should show error light when remote bot is not running`).toEqual(expected)
      expect(header()!.querySelector('.led-on')).toBeNull()
    }
  })

  it('Studio also shows "Bot reported <age>" and matching light for fresh, stale, and not-running remote bot', async () => {
    const cases: Array<{ label: string; ageMin: number; alive: boolean; expected: HeaderStatus[] }> = [
      { label: 'fresh', ageMin: 5, alive: true, expected: [{ words: 'Bot reported 5 min ago', light: 'on' }] },
      { label: 'stale', ageMin: 45, alive: true, expected: [{ words: 'Bot reported 45 min ago', light: 'err' }] },
      { label: 'not running', ageMin: 5, alive: false, expected: [{ words: 'Bot reported 5 min ago', light: 'err' }] }
    ]

    for (const c of cases) {
      const { user } = await home(
        { bot: NO_BOT, remote: remoteDoc(c.ageMin, c.alive) },
        f => installUxBridge(f)
      )
      const homeStatus = headerStatuses()
      expect(homeStatus).toEqual(c.expected)

      await visit(user, 'Studio')
      expect(headerStatuses(), `Studio should match Home for ${c.label} remote bot`).toEqual(c.expected)
    }
  })
})

describe('AU7 both bots present (remote and local on this computer)', () => {
  it('names both remote and local bot on other screens just like Home across stopped, running, and paused states', async () => {
    const cases: Array<{
      label: string
      ageMin: number
      remoteAlive: boolean
      localRunning: boolean
      localPaused: boolean
      screens: readonly ScreenTab[]
      expected: HeaderStatus[]
    }> = [
      {
        label: 'fresh remote + stopped local',
        ageMin: 5,
        remoteAlive: true,
        localRunning: false,
        localPaused: false,
        screens: OTHER_SCREENS,
        expected: [
          { words: 'Remote bot, 5 min ago', light: 'on' },
          { words: 'This computer: stopped', light: 'off' }
        ]
      },
      {
        label: 'fresh remote + running local',
        ageMin: 5,
        remoteAlive: true,
        localRunning: true,
        localPaused: false,
        screens: ['Clips', 'Research', 'Studio', 'Views'],
        expected: [
          { words: 'Remote bot, 5 min ago', light: 'on' },
          { words: 'This computer: running', light: 'on' }
        ]
      },
      {
        label: 'stale remote + paused local',
        ageMin: 45,
        remoteAlive: true,
        localRunning: true,
        localPaused: true,
        screens: ['Clips', 'Campaigns', 'Appeals', 'Studio'],
        expected: [
          { words: 'Remote bot, 45 min ago', light: 'err' },
          { words: 'This computer: paused', light: 'off' }
        ]
      }
    ]

    for (const c of cases) {
      const { user } = await home(
        {
          bot: {
            installed: true,
            running: c.localRunning,
            pid: c.localRunning ? 4242 : null,
            posting_on: false,
            paused_by_hand: c.localPaused
          },
          desk: null,
          remote: remoteDoc(c.ageMin, c.remoteAlive)
        },
        f => installUxBridge(f)
      )

      const homeStatus = headerStatuses()
      expect(homeStatus, `Home should disambiguate both bots (${c.label})`).toEqual(c.expected)

      for (const screenName of c.screens) {
        await visit(user, screenName)
        expect(headerStatuses(), `${screenName} should match Home when both bots exist (${c.label})`).toEqual(c.expected)
      }
    }
  })
})

describe('AU7 no bot installed and no remote bot', () => {
  it('shows "Not connected" with unlit light on Home and Shell screens, and never shows a lit light or bot state on Studio', async () => {
    const { user } = await home(
      { bot: NO_BOT, desk: null, remote: null },
      f => {
        localStorage.setItem('desk.readable', '1')
        installUxBridge(f)
      }
    )

    const expected: HeaderStatus[] = [{ words: 'Not connected', light: 'off' }]
    expect(headerStatuses()).toEqual(expected)

    for (const screenName of SHELL_SCREENS) {
      await visit(user, screenName)
      expect(headerStatuses(), `${screenName} should show "Not connected" with unlit light`).toEqual(expected)
      expect(header()!.querySelector('.led-on')).toBeNull()
      expect(header()!.querySelector('.led-err')).toBeNull()
    }

    await visit(user, 'Studio')
    const studioStatuses = headerStatuses()
    expect(header()!.querySelector('.led-on')).toBeNull()
    expect(header()!.querySelector('.led-err')).toBeNull()
    expect(header()!.textContent).not.toMatch(/Bot reported|Running|Paused|Stopped/)
    if (studioStatuses.length > 0) {
      expect(studioStatuses).toEqual(expected)
    }
  })
})

describe('AU7 moving between screens after the bot state changes', () => {
  it('updates every screen immediately after starting, pausing, resuming, and stopping this computer bot', async () => {
    const { user } = await home(
      {
        bot: { installed: true, running: false, pid: null, posting_on: true, paused_by_hand: false },
        desk: localDoc(),
        remote: null
      },
      f => {
        localStorage.setItem('accounts.postingConfirmed', '1')
        withAccounts([{ platform: 'youtube', handle: 'zz_au7_live', state: 'connected', posting: true }])(f)
        installUxBridge(f)
      }
    )

    // 1. Stopped on Home -> Clips, Research, Studio, Views all show Stopped (unlit)
    expect(headerStatuses()).toEqual([{ words: 'Stopped', light: 'off' }])
    for (const s of ['Clips', 'Research', 'Studio', 'Views'] as const) {
      await visit(user, s)
      expect(headerStatuses(), `${s} before start`).toEqual([{ words: 'Stopped', light: 'off' }])
    }

    // 2. Start on Home -> Clips, Campaigns, Studio, Views all show Running (lit)
    await visit(user, 'Home')
    await press(user, 'Start posting bot', header()!)
    expect(headerStatuses()).toEqual([{ words: 'Running', light: 'on' }])
    for (const s of ['Clips', 'Campaigns', 'Studio', 'Views'] as const) {
      await visit(user, s)
      expect(headerStatuses(), `${s} after start`).toEqual([{ words: 'Running', light: 'on' }])
    }

    // 3. Pause on Home -> Appeals, Clips, Studio all show Paused (unlit)
    await visit(user, 'Home')
    await press(user, 'Pause', header()!)
    expect(headerStatuses()).toEqual([{ words: 'Paused', light: 'off' }])
    for (const s of ['Appeals', 'Clips', 'Studio'] as const) {
      await visit(user, s)
      expect(headerStatuses(), `${s} after pause`).toEqual([{ words: 'Paused', light: 'off' }])
    }

    // 4. Resume on Home -> Research, Views show Running (lit)
    await visit(user, 'Home')
    await press(user, 'Resume', header()!)
    expect(headerStatuses()).toEqual([{ words: 'Running', light: 'on' }])
    for (const s of ['Research', 'Views'] as const) {
      await visit(user, s)
      expect(headerStatuses(), `${s} after resume`).toEqual([{ words: 'Running', light: 'on' }])
    }

    // 5. Stop on Home -> all six other screens return to Stopped (unlit)
    await visit(user, 'Home')
    await press(user, 'Stop', header()!)
    expect(headerStatuses()).toEqual([{ words: 'Stopped', light: 'off' }])
    for (const s of OTHER_SCREENS) {
      await visit(user, s)
      expect(headerStatuses(), `${s} after stop`).toEqual([{ words: 'Stopped', light: 'off' }])
      expect(header()!.textContent).not.toContain('Bot reported')
      expect(header()!.querySelector('.led-on')).toBeNull()
    }
  })
})
