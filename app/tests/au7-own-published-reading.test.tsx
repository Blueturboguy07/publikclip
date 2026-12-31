// @vitest-environment jsdom
// AU7: A computer that runs its own bot also publishes its status, so a published reading
// (source 'published', not 'local') is this very computer's own bot when its `time` equals
// `desk.time` in the local bot status answer. Then every screen shows ONE state ('Running',
// 'Paused', or 'Stopped') with a lit light only while running, never 'Remote bot, ...' and
// never 'Bot reported ...'. When the two times differ in either direction (published newer
// or published older), they are two different bots and every screen names both:
// 'Remote bot, <age>' and 'This computer: running|paused|stopped'.
import { cleanup, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { goTo } from './au/kit'
import { header, home, installUxBridge, press, tab, withAccounts } from './ux-kit'

afterEach(cleanup)

type ScreenTab = 'Home' | 'Clips' | 'Campaigns' | 'Appeals' | 'Research' | 'Studio' | 'Views'
type LedState = 'on' | 'off' | 'err' | 'none'
type HeaderStatus = { words: string; light: LedState }

const OTHER_SCREENS: readonly ScreenTab[] = ['Clips', 'Campaigns', 'Appeals', 'Research', 'Studio', 'Views']
const BOT_BUTTON_RE = /^(Stop|Start posting bot|Pause|Resume)$/

// Offset by 10s past the whole minute so floor(ageMinutes) stays stable during a test run.
const minutesAgo = (min: number, extraSec = 0) =>
  new Date(Date.now() - min * 60_000 - (10 + extraSec) * 1000).toISOString()

const statusDoc = (time: string, more: Record<string, unknown> = {}) => ({
  time,
  loop: { alive: true },
  paused: false,
  blocks: [],
  muted: [],
  posts: [],
  recent_posts: [],
  post_plan: [],
  accounts: [],
  ...more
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

interface BotConfig {
  installed: boolean
  running: boolean | null
  pid: number | null
  posting_on: boolean
  paused_by_hand: boolean
}

async function openWithPublished(opts: {
  bot: BotConfig
  desk: Record<string, unknown>
  getPublished: () => Record<string, unknown>
  handle: string
}) {
  return home(
    {
      bot: opts.bot,
      desk: opts.desk,
      remote: null
    },
    f => {
      withAccounts([{ platform: 'youtube', handle: opts.handle, state: 'connected', posting: opts.bot.posting_on }])(f)
      installUxBridge(f)
      f.answers.desk_read = () => ({ ok: true, source: 'published', status: opts.getPublished() })
    }
  )
}

async function checkAllScreens(
  user: Awaited<ReturnType<typeof home>>['user'],
  expected: HeaderStatus[],
  opts: { sameBot: boolean; noLitLight?: boolean; homeButton?: string; label: string }
) {
  const assertCurrent = (screenName: ScreenTab) => {
    const h = header()
    expect(h, `${screenName} header missing (${opts.label})`).not.toBeNull()
    const got = headerStatuses()
    expect(got, `${screenName} status mismatch (${opts.label})`).toEqual(expected)
    if (opts.sameBot) {
      expect(h!.textContent, `${screenName} must not mention Remote bot (${opts.label})`).not.toContain('Remote bot')
      expect(h!.textContent, `${screenName} must not mention Bot reported (${opts.label})`).not.toContain('Bot reported')
    }
    if (opts.noLitLight) {
      expect(h!.querySelector('.led-on'), `${screenName} must not show a lit light (${opts.label})`).toBeNull()
    }
    if (screenName === 'Home' && opts.homeButton) {
      expect(
        within(h!).getByRole('button', { name: opts.homeButton }),
        `Home should show "${opts.homeButton}" button (${opts.label})`
      ).toBeTruthy()
    }
    if (screenName !== 'Home') {
      expect(
        within(h!).queryByRole('button', { name: BOT_BUTTON_RE }),
        `${screenName} must not render bot control buttons (${opts.label})`
      ).toBeNull()
    }
  }

  assertCurrent('Home')
  for (const screenName of OTHER_SCREENS) {
    await visit(user, screenName)
    assertCurrent(screenName)
  }
}

describe('AU7 published reading with same time as local desk.time shows one own-bot state on every screen', () => {
  it('running own bot with same published time shows "Running" (lit) on Home and all other screens', async () => {
    const sharedTime = minutesAgo(5)
    const doc = statusDoc(sharedTime, { loop: { alive: true }, paused: false })

    const { user } = await openWithPublished({
      bot: { installed: true, running: true, pid: 4242, posting_on: true, paused_by_hand: false },
      desk: doc,
      getPublished: () => doc,
      handle: 'zz_au7_pub_running'
    })

    await checkAllScreens(user, [{ words: 'Running', light: 'on' }], {
      sameBot: true,
      homeButton: 'Stop',
      label: 'same time running'
    })
  })

  it('paused own bot (pause flag only in status document) with same published time shows "Paused" (unlit) on Home and all other screens', async () => {
    const sharedTime = minutesAgo(5)
    const doc = statusDoc(sharedTime, { loop: { alive: true }, paused: true })

    const { user } = await openWithPublished({
      bot: { installed: true, running: true, pid: 4242, posting_on: true, paused_by_hand: false },
      desk: doc,
      getPublished: () => doc,
      handle: 'zz_au7_pub_paused_doc'
    })

    await checkAllScreens(user, [{ words: 'Paused', light: 'off' }], {
      sameBot: true,
      noLitLight: true,
      label: 'same time paused in status doc'
    })
  })

  it('paused own bot (paused by hand) with same published time shows "Paused" (unlit) on Home and all other screens', async () => {
    const sharedTime = minutesAgo(5)
    const doc = statusDoc(sharedTime, { loop: { alive: true }, paused: false })

    const { user } = await openWithPublished({
      bot: { installed: true, running: true, pid: 4242, posting_on: true, paused_by_hand: true },
      desk: doc,
      getPublished: () => doc,
      handle: 'zz_au7_pub_paused_hand'
    })

    await checkAllScreens(user, [{ words: 'Paused', light: 'off' }], {
      sameBot: true,
      noLitLight: true,
      label: 'same time paused by hand'
    })
  })

  it('stopped own bot with same published time shows "Stopped" (unlit) on Home and all other screens', async () => {
    const sharedTime = minutesAgo(45)
    const doc = statusDoc(sharedTime, { loop: { alive: true }, paused: false })

    const { user } = await openWithPublished({
      bot: { installed: true, running: false, pid: null, posting_on: false, paused_by_hand: false },
      desk: doc,
      getPublished: () => doc,
      handle: 'zz_au7_pub_stopped'
    })

    await checkAllScreens(user, [{ words: 'Stopped', light: 'off' }], {
      sameBot: true,
      noLitLight: true,
      homeButton: 'Start posting bot',
      label: 'same time stopped'
    })
  })
})

describe('AU7 published reading with different time than local desk.time names both bots on every screen', () => {
  it('published newer than local names both bots across running, paused, and stopped local states on Home and all other screens', async () => {
    const cases: Array<{
      label: string
      localTime: string
      publishedTime: string
      publishedPaused?: boolean
      deskPaused?: boolean
      bot: BotConfig
      expected: HeaderStatus[]
    }> = [
      {
        label: 'published newer + local running (remote paused flag does not leak to local)',
        localTime: minutesAgo(20),
        publishedTime: minutesAgo(5),
        publishedPaused: true,
        deskPaused: false,
        bot: { installed: true, running: true, pid: 4242, posting_on: true, paused_by_hand: false },
        expected: [
          { words: 'Remote bot, 5 min ago', light: 'on' },
          { words: 'This computer: running', light: 'on' }
        ]
      },
      {
        label: 'published newer + local paused by hand',
        localTime: minutesAgo(20),
        publishedTime: minutesAgo(5),
        bot: { installed: true, running: true, pid: 4242, posting_on: true, paused_by_hand: true },
        expected: [
          { words: 'Remote bot, 5 min ago', light: 'on' },
          { words: 'This computer: paused', light: 'off' }
        ]
      },
      {
        label: 'published newer by seconds + local paused in desk doc only',
        localTime: minutesAgo(5, 5),
        publishedTime: minutesAgo(5, 0),
        publishedPaused: false,
        deskPaused: true,
        bot: { installed: true, running: true, pid: 4242, posting_on: true, paused_by_hand: false },
        expected: [
          { words: 'Remote bot, 5 min ago', light: 'on' },
          { words: 'This computer: paused', light: 'off' }
        ]
      },
      {
        label: 'published newer + local stopped',
        localTime: minutesAgo(20),
        publishedTime: minutesAgo(5),
        bot: { installed: true, running: false, pid: null, posting_on: false, paused_by_hand: false },
        expected: [
          { words: 'Remote bot, 5 min ago', light: 'on' },
          { words: 'This computer: stopped', light: 'off' }
        ]
      }
    ]

    for (const c of cases) {
      const { user } = await openWithPublished({
        bot: c.bot,
        desk: statusDoc(c.localTime, { loop: { alive: Boolean(c.bot.running) }, paused: Boolean(c.deskPaused) }),
        getPublished: () => statusDoc(c.publishedTime, { loop: { alive: true }, paused: Boolean(c.publishedPaused) }),
        handle: 'zz_au7_pub_newer'
      })

      await checkAllScreens(user, c.expected, { sameBot: false, label: c.label })
    }
  })

  it('published older than local names both bots across running, paused, and stopped local states on Home and all other screens', async () => {
    const cases: Array<{
      label: string
      localTime: string
      publishedTime: string
      bot: BotConfig
      expected: HeaderStatus[]
    }> = [
      {
        label: 'fresh published older + local running',
        localTime: minutesAgo(1),
        publishedTime: minutesAgo(8),
        bot: { installed: true, running: true, pid: 4242, posting_on: true, paused_by_hand: false },
        expected: [
          { words: 'Remote bot, 8 min ago', light: 'on' },
          { words: 'This computer: running', light: 'on' }
        ]
      },
      {
        label: 'published older by seconds + local paused',
        localTime: minutesAgo(5, 0),
        publishedTime: minutesAgo(5, 5),
        bot: { installed: true, running: true, pid: 4242, posting_on: true, paused_by_hand: true },
        expected: [
          { words: 'Remote bot, 5 min ago', light: 'on' },
          { words: 'This computer: paused', light: 'off' }
        ]
      },
      {
        label: 'stale published older + local stopped',
        localTime: minutesAgo(1),
        publishedTime: minutesAgo(45),
        bot: { installed: true, running: false, pid: null, posting_on: false, paused_by_hand: false },
        expected: [
          { words: 'Remote bot, 45 min ago', light: 'err' },
          { words: 'This computer: stopped', light: 'off' }
        ]
      }
    ]

    for (const c of cases) {
      const { user } = await openWithPublished({
        bot: c.bot,
        desk: statusDoc(c.localTime, { loop: { alive: Boolean(c.bot.running) }, paused: false }),
        getPublished: () => statusDoc(c.publishedTime, { loop: { alive: true }, paused: false }),
        handle: 'zz_au7_pub_older'
      })

      await checkAllScreens(user, c.expected, { sameBot: false, label: c.label })
    }
  })
})

describe('AU7 published reading changes from same time to a newer time after Read again', () => {
  it('switches from one own-bot state to both bots on Home and every other screen after pressing Read again', async () => {
    const localTime = minutesAgo(15)
    const newerPublishedTime = minutesAgo(3)
    let published = statusDoc(localTime, { loop: { alive: true }, paused: false })

    const { fake, user } = await openWithPublished({
      bot: { installed: true, running: true, pid: 4242, posting_on: true, paused_by_hand: false },
      desk: statusDoc(localTime, { loop: { alive: true }, paused: false }),
      getPublished: () => published,
      handle: 'zz_au7_pub_read_again'
    })

    // Initially same time as desk.time: every screen shows ONE state ("Running").
    await checkAllScreens(user, [{ words: 'Running', light: 'on' }], {
      sameBot: true,
      homeButton: 'Stop',
      label: 'before Read again'
    })

    // Another computer publishes a newer reading while this computer's desk.time stays older.
    await visit(user, 'Home')
    published = statusDoc(newerPublishedTime, { loop: { alive: true }, paused: false })
    const readsBefore = fake.other.filter((c: { cmd: string }) => c.cmd === 'desk_read').length

    await press(user, 'Read again', document.body)

    const readsAfter = fake.other.filter((c: { cmd: string }) => c.cmd === 'desk_read').length
    expect(readsAfter).toBeGreaterThan(readsBefore)

    // Now the published time differs from desk.time: every screen names both bots.
    await checkAllScreens(
      user,
      [
        { words: 'Remote bot, 3 min ago', light: 'on' },
        { words: 'This computer: running', light: 'on' }
      ],
      {
        sameBot: false,
        homeButton: 'Stop',
        label: 'after Read again with newer published time'
      }
    )
  })
})
