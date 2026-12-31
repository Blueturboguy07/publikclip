// @vitest-environment jsdom
// RL1: a reach judgement in another computer's status reaches the user, in the
// Home accounts table and in the chat's "Account health" card. Every case starts
// at the raw answer of the Tauri command and goes through the real bridge to
// what is rendered.
import { cleanup, render } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as fc from 'fast-check'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { findChatNavButton, formatTurnOk } from './ai-chat-adapter'
import { installChatBridge } from './ai-chat-kit'
import { settle, tab } from './au/kit'

const LABELS = ['Likely shadowbanned', 'Low views', 'Low reach', 'Healthy']
const HANDLE = 'otherpc_reels'

afterEach(() => {
  cleanup()
  localStorage.clear()
  sessionStorage.clear()
})

function judgement(state: string, extra: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    state,
    median: 3,
    sampled: 3,
    views: [1, 3, 9],
    reason: 'the last posts got few views',
    suggestions: [{ code: 'rest', text: 'Rest the account for two days.' }],
    ...extra
  }
}

function remoteAccount(handle: string, reach: unknown, omit = false): Record<string, unknown> {
  const account: Record<string, unknown> = {
    id: `rem_${handle}`,
    platform: 'instagram',
    handle,
    display_name: handle,
    computer: 'Studio PC',
    state: 'connected',
    state_why: null,
    active_on_remote: true,
    posts_today: 1,
    last_post_at: new Date().toISOString(),
    views: 5,
    posts_count: 3,
    url: null,
    read_only: true
  }
  if (!omit) account.reach = reach
  return account
}

function answer(accounts: Record<string, unknown>[]) {
  const now = new Date().toISOString()
  return {
    ok: true,
    configured: true,
    source: { kind: 'folder', name: 'Studio PC', url: null, branch: null, path: '/tmp/other' },
    computer: 'Studio PC',
    status_time: now,
    fetched_at: now,
    age_minutes: 0,
    stale: false,
    offline: false,
    refreshed: true,
    refresh_error: null,
    accounts,
    posts: [],
    totals: { posts_today: 1, views: 5 }
  }
}

async function openApp(accounts: Record<string, unknown>[]) {
  cleanup()
  localStorage.clear()
  sessionStorage.clear()
  vi.resetModules()
  const { default: App } = await import('../src/App')
  installChatBridge({ model: () => formatTurnOk({ reply: 'Here.', blocks: [{ type: 'health' }] }) })
  const tauri = (window as unknown as { __TAURI_INTERNALS__: { invoke: (cmd: string, args?: any) => Promise<unknown> } }).__TAURI_INTERNALS__
  const rest = tauri.invoke
  let asked = 0
  tauri.invoke = async (cmd: string, args: any = {}) => {
    if (cmd === 'bot_app' && args.verb === 'other-computer-status') {
      asked += 1
      return answer(accounts)
    }
    return rest(cmd, args)
  }
  const user = userEvent.setup()
  render(<App />)
  await settle(60)
  await user.click(tab('Home')!)
  await settle(60)
  expect(asked, 'the app asked for the other computer').toBeGreaterThan(0)
  return user
}

const textOf = (el: Element) => el.textContent ?? ''
const labelsIn = (el: Element) => LABELS.filter((label) => textOf(el).includes(label))

function homeRow(handle: string): HTMLElement {
  const rows = [...document.querySelectorAll('article')].filter((a) => textOf(a).includes(`@${handle}`))
  expect(rows, `one Home row for @${handle}`).toHaveLength(1)
  return rows[0]
}

async function healthItems(user: ReturnType<typeof userEvent.setup>): Promise<HTMLElement[]> {
  await user.click(findChatNavButton()!)
  await settle(60)
  const choice = [...document.querySelectorAll('button')].find((b) => b.textContent === 'Account health')
  expect(choice, 'the "Account health" choice in the chat').toBeTruthy()
  await user.click(choice!)
  await settle(120)
  const items = [...document.querySelectorAll<HTMLElement>('[data-block="health"] li.aic-health')]
  expect(items.length, 'the Account health card lists accounts').toBeGreaterThan(0)
  return items
}

const SHOWN = [
  { state: 'likely_shadowbanned', table: 'Likely shadowbanned', chat: 'Likely shadowbanned' },
  { state: 'low', table: 'Low views', chat: 'Low reach' }
]

describe('RL1 Home accounts table', () => {
  it.each(SHOWN)('RL1 $state is shown as "$table"', async ({ state, table }) => {
    await openApp([remoteAccount(HANDLE, judgement(state))])
    expect(labelsIn(homeRow(HANDLE))).toEqual([table])
  })

  it.each(['ok', 'unknown'])('RL1 %s shows no label of a bad reach', async (state) => {
    await openApp([remoteAccount(HANDLE, judgement(state))])
    expect(labelsIn(homeRow(HANDLE)).filter((l) => l !== 'Healthy')).toEqual([])
  })

  it('RL1 two accounts of the other computer each get their own judgement', async () => {
    await openApp([
      remoteAccount('first_pc', judgement('likely_shadowbanned')),
      remoteAccount('second_pc', judgement('low'))
    ])
    expect(labelsIn(homeRow('first_pc'))).toEqual(['Likely shadowbanned'])
    expect(labelsIn(homeRow('second_pc'))).toEqual(['Low views'])
    const others = [...document.querySelectorAll('article')].filter((a) => !textOf(a).includes('_pc'))
    for (const row of others) expect(labelsIn(row), textOf(row).slice(0, 80)).toEqual([])
  })
})

describe('RL1 chat "Account health" card', () => {
  it.each([...SHOWN, { state: 'ok', table: '', chat: 'Healthy' }])(
    'RL1 $state is shown as "$chat"',
    async ({ state, chat }) => {
      const user = await openApp([remoteAccount(HANDLE, judgement(state))])
      const mine = (await healthItems(user)).filter((li) => textOf(li).includes(HANDLE))
      expect(mine, 'the card lists the account of the other computer').toHaveLength(1)
      expect(labelsIn(mine[0])).toEqual([chat])
    }
  )
})

const MALFORMED: [string, unknown][] = [
  ['null', null],
  ['a word', 'likely_shadowbanned'],
  ['a number', 7],
  ['true', true],
  ['a list', [judgement('low')]],
  ['an empty object', {}],
  ['an unknown state', judgement('banned')],
  ['a state in other letters', judgement('LOW')],
  ['a state that is a number', judgement(1 as unknown as string)],
  ['a state that is a list', judgement(['low'] as unknown as string)]
]

function expectIntactRow(row: HTMLElement) {
  expect(textOf(row)).toContain(`@${HANDLE}`)
  expect(textOf(row)).toContain('Connected')
  expect(textOf(row)).toContain('Studio PC')
  expect(textOf(row)).not.toMatch(/undefined|NaN|\[object|Infinity/)
}

describe('RL1 a missing or malformed reach', () => {
  it('RL1 a missing reach shows no label and keeps the row', async () => {
    await openApp([remoteAccount(HANDLE, undefined, true)])
    expectIntactRow(homeRow(HANDLE))
    expect(labelsIn(homeRow(HANDLE))).toEqual([])
  })

  it.each(MALFORMED)('RL1 reach that is %s shows no label and keeps the row', async (_name, reach) => {
    await openApp([remoteAccount(HANDLE, reach)])
    expectIntactRow(homeRow(HANDLE))
    expect(labelsIn(homeRow(HANDLE))).toEqual([])
  })

  const BAD = /7771|7,771|8882|8,882|lots|many|true|null/

  it.each([
    ['every value is bad', { views: [-7771, 'lots', null, true, {}], median: -8882, sampled: 'many' }],
    ['good and bad views are mixed', { views: [4, -7771, 'lots', null, true, {}, 6] }],
    ['the median alone is negative', { median: -8882 }],
    ['the median alone is a word', { median: 'lots' }],
    ['the sample count is a word', { sampled: 'many' }]
  ])('RL1 negative or non-number values are never shown: %s', async (_name, extra) => {
    await openApp([remoteAccount(HANDLE, judgement('low', extra))])
    const row = homeRow(HANDLE)
    expectIntactRow(row)
    const spoken = [...row.querySelectorAll('[title],[aria-label]')]
      .map((el) => `${el.getAttribute('title')} ${el.getAttribute('aria-label')}`)
    expect([textOf(row), ...spoken].join(' ').replace(/ null\b/g, '')).not.toMatch(BAD)
    expect(labelsIn(row).filter((l) => l !== 'Low views')).toEqual([])
  })

  it('RL1 tips without text are left out', async () => {
    await openApp([
      remoteAccount(HANDLE, judgement('low', {
        suggestions: [{ code: 'no_text' }, { code: 'n', text: 42 }, null, 'loose words', { code: 'ok', text: 'A real tip.' }]
      }))
    ])
    const row = homeRow(HANDLE)
    expectIntactRow(row)
    expect(textOf(row)).not.toMatch(/no_text|loose words|42/)
    for (const li of row.querySelectorAll('li')) expect(textOf(li).trim()).not.toBe('')
  })

  it('RL1 suggestions that are not a list keep the row', async () => {
    await openApp([remoteAccount(HANDLE, judgement('low', { suggestions: 'rest', views: 'none' }))])
    const row = homeRow(HANDLE)
    expectIntactRow(row)
    expect(labelsIn(row).filter((l) => l !== 'Low views')).toEqual([])
  })

  it('RL1 property: whatever arrives, no label that the state does not give', async () => {
    const state = fc.oneof(
      fc.constantFrom('likely_shadowbanned', 'low', 'ok', 'unknown'),
      fc.constantFrom('', 'banned', 'Low'),
      fc.constantFrom<unknown>(null, 3, false, [], {})
    )
    const junk = fc.oneof(fc.integer({ min: -50, max: 50 }), fc.constantFrom<unknown>(null, 'x', true, [], {}))
    const reach = fc.oneof(
      { weight: 1, arbitrary: fc.constantFrom<unknown>(null, 'low', 4, [], true) },
      {
        weight: 4,
        arbitrary: fc.record(
          {
            state,
            median: junk,
            sampled: junk,
            views: fc.oneof(junk, fc.array(junk, { maxLength: 6 })),
            reason: junk,
            suggestions: fc.oneof(
              junk,
              fc.array(fc.oneof(junk, fc.record({ code: junk, text: junk }, { requiredKeys: [] })), { maxLength: 4 })
            )
          },
          { requiredKeys: [] }
        )
      }
    )
    const allowed: Record<string, string[]> = {
      likely_shadowbanned: ['Likely shadowbanned'],
      low: ['Low views'],
      ok: ['Healthy'],
      unknown: []
    }
    await fc.assert(
      fc.asyncProperty(reach, async (value) => {
        await openApp([remoteAccount(HANDLE, value)])
        const row = homeRow(HANDLE)
        expectIntactRow(row)
        const word = value && typeof value === 'object' && !Array.isArray(value)
          ? (value as { state?: unknown }).state
          : undefined
        const ok = typeof word === 'string' && Object.hasOwn(allowed, word) ? allowed[word] : []
        expect(labelsIn(row).filter((l) => !ok.includes(l))).toEqual([])
      }),
      { seed: 20261230, numRuns: 30 }
    )
  }, 120_000)
})
