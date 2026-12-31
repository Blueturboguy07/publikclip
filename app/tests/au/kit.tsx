// Renders the whole app against the faked computer, the way a person opens it.
// Nothing below the app is mocked except the Tauri bridge itself (tests/au/fake.js).
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as fc from 'fast-check'
import { vi } from 'vitest'
// @ts-expect-error plain JavaScript shared with the browser check
import { installFake } from './fake.js'

class Seen { observe() {} unobserve() {} disconnect() {} }
globalThis.ResizeObserver ??= Seen as unknown as typeof ResizeObserver
HTMLElement.prototype.scrollIntoView ??= () => {}
// jsdom has no modal dialogs. This does what the HTML standard says a browser does.
if (!HTMLDialogElement.prototype.showModal) {
  const before = new WeakMap<HTMLDialogElement, Element | null>()
  HTMLDialogElement.prototype.showModal = function () {
    before.set(this, document.activeElement)
    this.setAttribute('open', '')
    ;(this.querySelector<HTMLElement>('[autofocus], button, [href], input, select, textarea') ?? this).focus()
  }
  HTMLDialogElement.prototype.close = function () {
    if (!this.hasAttribute('open')) return
    this.removeAttribute('open')
    const back = before.get(this)
    if (back instanceof HTMLElement && back.isConnected) back.focus()
    this.dispatchEvent(new Event('close'))
  }
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape' || e.defaultPrevented) return
    const open = [...document.querySelectorAll('dialog[open]')].pop() as HTMLDialogElement | undefined
    if (open && open.dispatchEvent(new Event('cancel', { cancelable: true }))) open.close()
  })
}

export const SEED = 20261224
export const PLATFORMS = ['youtube', 'instagram', 'tiktok'] as const
export const STATES = ['connected', 'sign_in_again', 'paused', 'blocked', 'not_connected', 'wrong_account'] as const
export const ENGINES = ['publik', 'claude', 'gemini', 'ollama'] as const
export const PLATFORM_NAME = { youtube: 'YouTube', instagram: 'Instagram', tiktok: 'TikTok' } as const
export const STATE_WORD = { connected: 'Connected', sign_in_again: 'Sign in', paused: 'Paused', blocked: 'Blocked', not_connected: 'Not connected', wrong_account: 'Wrong account' } as const
export const NO_BOT = { installed: false, running: null, pid: null, posting_on: false }

/** made-up account names only */
export const nameArb = fc.tuple(fc.constantFrom('zz_alpha', 'zz_beta', 'zz_gamma', 'zz_delta', 'made_up_show', 'quorble', 'blimfen'), fc.integer({ min: 0, max: 99 })).map(([a, n]) => `${a}${n}`)
export const accountArb = fc.record({
  platform: fc.constantFrom(...PLATFORMS),
  handle: nameArb,
  state: fc.constantFrom(...STATES),
  posting: fc.boolean(),
  views: fc.option(fc.integer({ min: 0, max: 5_000_000 }), { nil: null }),
  posts_today: fc.option(fc.integer({ min: 0, max: 20 }), { nil: null })
})
export const accountsArb = (min = 1, max = 4) => fc.uniqueArray(accountArb, { minLength: min, maxLength: max, selector: a => a.handle })
export const withAccounts = (list: any[]) => (f: any) => { f.state.accounts = list.map(a => f.account({ active: a.state !== 'paused', ...a })) }

export const settle = (ms = 25) => act(async () => { await new Promise(r => setTimeout(r, ms)) })

export async function open(init: object = {}, prepare?: (fake: any) => void) {
  cleanup()
  localStorage.clear()
  sessionStorage.clear()
  vi.resetModules() // a fresh app: nothing remembered from the run before
  const fake = installFake(window, init)
  prepare?.(fake)
  const App = (await import('../../src/App')).default
  const user = userEvent.setup()
  render(<App />)
  await settle()
  return { fake, user }
}
type User = ReturnType<typeof userEvent.setup>
export const tab = (name: string) => within(screen.getAllByRole('navigation')[0]).queryByRole('button', { name })
export const goTo = async (user: User, name: string) => {
  const t = tab(name)
  if (!t) throw new Error(`there is no "${name}" tab in the app's navigation`)
  await user.click(t)
  await settle()
}
export async function home(init: object = {}, prepare?: (fake: any) => void) {
  const run = await open(init, prepare)
  await goTo(run.user, 'Home')
  return run
}
export const text = (el: Element | null = document.body) => (el?.textContent ?? '').replace(/\s+/g, ' ').trim()
export const header = () => document.querySelector('header')
export const rows = () => [...document.querySelectorAll<HTMLElement>('[data-account-id]')]
export const rowOf = (id: string) => document.querySelector<HTMLElement>(`[data-account-id="${id}"]`)!
/** the value shown under one of a row's labels */
export const cell = (row: HTMLElement, label: string) => {
  const tag = [...row.querySelectorAll('span')].find(s => s.textContent === label && s.children.length === 0)
  if (!tag) throw new Error(`no "${label}" cell`)
  return text(tag.parentElement).slice(label.length).trim()
}
export const toggle = (row: HTMLElement) => within(row).getByRole('switch') as HTMLButtonElement
export const moreButton = (row: HTMLElement) => within(row).getByRole('button', { name: /more/i })
export async function menu(user: User, row: HTMLElement) {
  await user.click(moreButton(row))
  await settle()
  return screen.getAllByRole('menuitem').map(m => text(m))
}
export const choose = async (user: User, row: HTMLElement, item: string) => {
  await menu(user, row)
  await user.click(screen.getByRole('menuitem', { name: item }))
  await settle()
}
export const dialog = () => screen.queryByRole('dialog') ?? screen.queryByRole('alertdialog')
export const inDialog = () => within(dialog()!)
export const press = async (user: User, name: string | RegExp, from: HTMLElement = document.body) => {
  await user.click(within(from).getByRole('button', { name }))
  await settle()
}
export const clickOutside = async () => {
  const d = document.querySelector('dialog[open]')!
  fireEvent.mouseDown(d)
  fireEvent.mouseUp(d)
  fireEvent.click(d)
  await settle()
}
export const passwordFields = () => document.querySelectorAll('input[type="password"]').length
export const posting = (fake: any) => fake.of('account-set').filter((c: any) => fake.flags(c.args).posting === 'true')
export const acted = (fake: any) => fake.calls.filter((c: any) => c.verb !== 'status').map((c: any) => c.verb)

export const prop = async <T,>(arb: fc.Arbitrary<T>, run: (value: T) => Promise<void>, numRuns = 25) => {
  await fc.assert(fc.asyncProperty(arb, async v => { await run(v) }), { seed: SEED, numRuns })
}
