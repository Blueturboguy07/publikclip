/**
 * Shared jsdom harness for mounting the REAL `<App />` (or `<ClipEditor />`) against the
 * REAL bot CLI through `desktop-bridge.ts`.
 */
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, vi } from 'vitest'
import {
  installRealBotBridge,
  type InstallRealBridgeOptions,
  type RealBridgeHandle
} from './desktop-bridge'

class FakeResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

export function installJsdomPolyfills(): void {
  globalThis.ResizeObserver ??= FakeResizeObserver as unknown as typeof ResizeObserver
  if (typeof HTMLElement !== 'undefined') {
    HTMLElement.prototype.scrollIntoView ??= () => {}
  }
  if (typeof HTMLDialogElement !== 'undefined' && !HTMLDialogElement.prototype.showModal) {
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
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape' || e.defaultPrevented) return
      const open = [...document.querySelectorAll('dialog[open]')].pop() as HTMLDialogElement | undefined
      if (open && open.dispatchEvent(new Event('cancel', { cancelable: true }))) open.close()
    })
  }
}

export const settle = (ms = 40) =>
  act(async () => {
    await new Promise((r) => setTimeout(r, ms))
  })

export type User = ReturnType<typeof userEvent.setup>

let currentBridge: RealBridgeHandle | undefined

export function openWireBridge(opts: InstallRealBridgeOptions): RealBridgeHandle {
  currentBridge = installRealBotBridge(window, opts)
  return currentBridge
}

export async function closeRealApp(): Promise<void> {
  cleanup()
  await currentBridge?.waitForIdle()
  currentBridge = undefined
}

export async function waitForDialogClose(dialog: HTMLElement): Promise<void> {
  await waitFor(() => {
    expect(dialog.isConnected && dialog.hasAttribute('open')).toBe(false)
  }, { timeout: 15_000 })
}

export async function openRealApp(
  opts: InstallRealBridgeOptions
): Promise<{ bridge: RealBridgeHandle; user: User }> {
  installJsdomPolyfills()
  await closeRealApp()
  localStorage.clear()
  sessionStorage.clear()
  vi.resetModules()
  const bridge = openWireBridge(opts)
  const App = (await import('../../src/App')).default
  const user = userEvent.setup()
  render(<App />)
  await waitFor(
    () => {
      expect(bridge.of('status').length).toBeGreaterThanOrEqual(1)
    },
    { timeout: 15_000 }
  )
  await settle(80)
  return { bridge, user }
}

export function navButton(name: string | RegExp): HTMLElement {
  const nav = screen.getAllByRole('navigation')[0]
  return within(nav).getByRole('button', { name })
}

export type ClickTarget = HTMLElement | (() => HTMLElement)

function isControlDisabled(el: HTMLElement): boolean {
  if ('disabled' in el && Boolean((el as HTMLButtonElement | HTMLInputElement | HTMLSelectElement).disabled)) {
    return true
  }
  if (el.getAttribute('aria-disabled') === 'true') return true
  const fieldset = el.closest('fieldset')
  if (fieldset && fieldset.disabled) return true
  return false
}

/**
 * Wait until a control is present, connected, and enabled (not disabled / aria-disabled),
 * then click it — just as a real person waits for a busy control to settle before clicking.
 */
export async function clickWhenEnabled(
  user: User,
  target: ClickTarget,
  timeout = 15_000
): Promise<HTMLElement> {
  let resolved: HTMLElement | null = null
  await waitFor(
    () => {
      const el = typeof target === 'function' ? target() : target
      expect(el).toBeTruthy()
      expect(el.isConnected).toBe(true)
      expect(isControlDisabled(el)).toBe(false)
      resolved = el
    },
    { timeout }
  )
  await user.click(resolved!)
  return resolved!
}

export function visibleMessages(): string {
  const selectors = [
    '[role="alert"]',
    '[role="status"]',
    '.ux-banner',
    '.ux-settings-err',
    '.ux-settings-ok',
    '.ux-caption-err',
    '.ux-caption-ok',
    '.ux-appeal-msg',
    '.ux-err',
    '.dk-banner'
  ]
  const seen = new Set<string>()
  const parts: string[] = []
  for (const el of document.querySelectorAll<HTMLElement>(selectors.join(', '))) {
    const txt = (el.textContent ?? '').replace(/\s+/g, ' ').trim()
    if (txt && !seen.has(txt)) {
      seen.add(txt)
      parts.push(txt)
    }
  }
  return parts.length > 0 ? parts.join(' | ') : '(none)'
}

export async function goToTab(user: User, name: string | RegExp): Promise<void> {
  await clickWhenEnabled(user, () => navButton(name))
  await settle(120)
}

export function rowOf(accountId: string): HTMLElement {
  const el = document.querySelector<HTMLElement>(`[data-account-id="${accountId}"]`)
  if (!el) throw new Error(`Account row not found for id=${accountId}`)
  return el
}

export async function chooseRowMenu(
  user: User,
  row: HTMLElement | (() => HTMLElement),
  itemLabel: string | RegExp
): Promise<void> {
  await clickWhenEnabled(user, () =>
    within(typeof row === 'function' ? row() : row).getByRole('button', { name: /more/i })
  )
  await settle(40)
  await clickWhenEnabled(user, () => screen.getByRole('menuitem', { name: itemLabel }))
  await settle(80)
}

export function openDialog(): HTMLElement {
  const d = screen.queryByRole('dialog') ?? screen.queryByRole('alertdialog')
  if (!d) throw new Error('Expected an open dialog, found none')
  return d
}

export async function waitForNewCall(
  bridge: RealBridgeHandle,
  verb: string,
  prevCount: number,
  timeout = 15_000
) {
  try {
    await waitFor(
      () => {
        expect(bridge.of(verb).length).toBeGreaterThan(prevCount)
      },
      { timeout }
    )
  } catch (err) {
    const count = bridge.of(verb).length
    const msg = visibleMessages()
    const recent = bridge.calls
      .slice(-5)
      .map((c) => `${c.verb}(ok=${String((c.answer as { ok?: unknown } | null)?.ok ?? '?')})`)
      .join(', ')
    throw new Error(
      `waitForNewCall("${verb}") timed out: expected > ${prevCount}, got ${count}; visible message: ${msg}; recent calls: [${recent}]`,
      { cause: err }
    )
  }
  return bridge.of(verb)[bridge.of(verb).length - 1]
}
