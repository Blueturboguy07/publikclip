// @vitest-environment jsdom
// Independent specification-derived tests for the one-time feedback step
// ("Found a bug? Have an idea?"), authored from the spec and app/src/publik-report.d.ts.
// Drives the real <App /> like a person (clicks, focus/blur, dialogs, video run, restart).
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { goTab, installUxBBridge, makeBaseDesk, settle, tab, withAccounts } from './ux-b-kit'
// @ts-expect-error plain JavaScript shared with browser checks
import { installFake } from './au/fake.js'
import { installJsdomPolyfills } from './wire/ui-kit'

installJsdomPolyfills()

if (typeof document.elementsFromPoint !== 'function') {
  document.elementsFromPoint = () => (document.body ? [document.body] : [])
}

HTMLCanvasElement.prototype.getContext = (() => ({
  fillStyle: '',
  clearRect: () => {},
  fillRect: () => {},
  getImageData: () => ({ data: new Uint8ClampedArray([17, 17, 17, 255]) })
})) as unknown as typeof HTMLCanvasElement.prototype.getContext

// Provide realistic browser box metrics for connected visible elements in jsdom
const origGetBoundingClientRect = Element.prototype.getBoundingClientRect
Element.prototype.getBoundingClientRect = function getBoundingClientRect() {
  const rect = origGetBoundingClientRect.call(this)
  if (rect.width > 0 || rect.height > 0) return rect
  if (!this.isConnected) return rect
  const style = window.getComputedStyle(this)
  if (style.display === 'none' || style.visibility === 'hidden') return rect
  return {
    x: 1120,
    y: 12,
    top: 12,
    left: 1120,
    right: 1240,
    bottom: 44,
    width: 120,
    height: 32,
    toJSON() {
      return this
    }
  } as DOMRect
}

const STEP_TITLE = /Found a bug\?\s*Have an idea\?/i
const WAIT_SHOW_MS = 4500
const WAIT_QUIET_MS = 3000

const REPORT_COLORS = {
  bg: '#111111',
  surface: '#1a1a1a',
  text: '#ffffff',
  muted: '#aaaaaa',
  line: '#333333',
  font: 'sans-serif'
}

interface AppSession {
  user: ReturnType<typeof userEvent.setup>
  fake: ReturnType<typeof installFake>
  emitTauriEvent: (event: string, payload?: unknown) => Promise<void>
  listenedEvents: () => string[]
  setFocused: (focused: boolean) => void
  restart: () => Promise<void>
  unmount: () => void
}

async function waitMs(ms: number) {
  await act(async () => {
    await new Promise((r) => setTimeout(r, ms))
  })
}

function allRoots(): Array<Document | ShadowRoot> {
  const roots: Array<Document | ShadowRoot> = [document]
  const walk = (root: Document | ShadowRoot | Element) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) {
        roots.push(el.shadowRoot)
        walk(el.shadowRoot)
      }
    }
  }
  walk(document)
  return roots
}

function isDeepVisible(el: HTMLElement): boolean {
  let cur: Node | null = el
  while (cur) {
    if (cur instanceof HTMLElement) {
      if (cur.hidden) return false
      if (cur.tagName === 'DIALOG' && !cur.hasAttribute('open')) return false
      const st = window.getComputedStyle(cur)
      if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false
    }
    if (cur.parentNode) {
      cur = cur.parentNode
    } else if (cur instanceof ShadowRoot) {
      cur = cur.host
    } else {
      cur = null
    }
  }
  return true
}

function queryDeepText(pattern: RegExp): HTMLElement | null {
  for (const root of allRoots()) {
    for (const el of root.querySelectorAll<HTMLElement>('*')) {
      if (el.tagName === 'SCRIPT' || el.tagName === 'STYLE') continue
      if (!isDeepVisible(el)) continue
      const direct = [...el.childNodes]
        .filter((n) => n.nodeType === Node.TEXT_NODE)
        .map((n) => n.textContent ?? '')
        .join('')
      if (pattern.test(direct) || (el.children.length === 0 && pattern.test(el.textContent ?? ''))) {
        return el
      }
    }
  }
  return null
}

function queryDeepButton(pattern: RegExp): HTMLButtonElement | null {
  for (const root of allRoots()) {
    for (const btn of root.querySelectorAll<HTMLButtonElement>('button')) {
      if (!isDeepVisible(btn)) continue
      const label = (btn.getAttribute('aria-label') ?? btn.textContent ?? '').trim()
      if (pattern.test(label)) return btn
    }
  }
  return null
}

function queryDeepElement(selector: string): HTMLElement | null {
  for (const root of allRoots()) {
    for (const found of root.querySelectorAll<HTMLElement>(selector)) {
      if (isDeepVisible(found)) return found
    }
  }
  return null
}

function queryOpenDialog(): HTMLElement | null {
  return (
    document.querySelector<HTMLElement>('dialog[open]') ??
    document.querySelector<HTMLElement>('[role="dialog"], [role="alertdialog"]')
  )
}

async function waitForStep(): Promise<HTMLElement> {
  return await waitFor(
    () => {
      const el = queryDeepText(STEP_TITLE)
      if (!el) throw new Error('Feedback step did not appear yet')
      return el
    },
    { timeout: WAIT_SHOW_MS, interval: 40 }
  )
}

async function expectStepAbsentFor(ms = WAIT_QUIET_MS) {
  await waitMs(ms)
  expect(queryDeepText(STEP_TITLE)).toBeNull()
}

function cleanupDomOverlays() {
  for (const el of [...document.body.children]) {
    if (el.id !== 'root') el.remove()
  }
}

async function mountRealApp(
  opts: {
    onboarded: boolean
    withAccount?: boolean
    initialFocused?: boolean
    preserveStorage?: boolean
    prepare?: (fake: ReturnType<typeof installFake>) => void
  } = { onboarded: true }
): Promise<AppSession> {
  if (!opts.preserveStorage) {
    localStorage.clear()
    sessionStorage.clear()
  }

  let isFocused = opts.initialFocused ?? true
  vi.spyOn(document, 'hasFocus').mockImplementation(() => isFocused)
  // Desktop window can lose focus while remaining visible on screen
  Object.defineProperty(document, 'hidden', {
    configurable: true,
    get: () => false
  })
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    get: () => 'visible'
  })

  const listened = new Set<string>()
  let bridgeHandle!: ReturnType<typeof installUxBBridge>
  let currentFake!: ReturnType<typeof installFake>
  let rendered!: ReturnType<typeof render>

  const boot = async (prevState?: Record<string, unknown>) => {
    vi.resetModules()
    delete (window as unknown as Record<string, unknown>).PublikReport

    const initState = prevState ?? {
      bot: { installed: true, running: true, pid: 4242, posting_on: Boolean(opts.withAccount) },
      setup: { has_gemini_key: true, onboarded: opts.onboarded }
    }
    const fake = installFake(window, initState)
    if (!prevState && opts.withAccount) {
      withAccounts([
        { id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }
      ])(fake)
      fake.state.desk = makeBaseDesk()
    }
    bridgeHandle = installUxBBridge(fake)

    const tauri = (
      window as unknown as Record<
        string,
        { invoke: (c: string, a?: Record<string, unknown>) => Promise<unknown> }
      >
    ).__TAURI_INTERNALS__
    const prevInvoke = tauri.invoke
    tauri.invoke = async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'plugin:event|listen' && args?.event) {
        listened.add(String(args.event))
      }
      return prevInvoke(cmd, args)
    }

    opts.prepare?.(fake)
    currentFake = fake

    const [{ default: App }, { setupReport }, { refreshBotApp, resetBotApp }] = await Promise.all([
      import('../src/App'),
      import('../src/report'),
      import('../src/accounts/useBotApp')
    ])

    setupReport(REPORT_COLORS)
    resetBotApp?.()
    await refreshBotApp()

    rendered = render(<App />)
    await settle(80)
  }

  await boot()

  const user = userEvent.setup()

  const setFocused = (focused: boolean) => {
    isFocused = focused
    act(() => {
      window.dispatchEvent(new Event(focused ? 'focus' : 'blur'))
      document.dispatchEvent(new Event('visibilitychange'))
    })
  }

  const restart = async () => {
    const savedState = structuredClone(currentFake.state)
    try {
      window.PublikReport?.closeReport?.()
    } catch {
      // ignore
    }
    rendered.unmount()
    cleanup()
    cleanupDomOverlays()
    // Preserve localStorage and fake backend state to model a real app restart
    await boot(savedState)
  }

  return {
    user,
    get fake() {
      return currentFake
    },
    emitTauriEvent: (event: string, payload?: unknown) => bridgeHandle.emitTauriEvent(event, payload),
    listenedEvents: () => [...listened],
    setFocused,
    restart,
    unmount: () => rendered.unmount()
  }
}

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
  cleanupDomOverlays()
})

afterEach(() => {
  try {
    window.PublikReport?.closeReport?.()
  } catch {
    // ignore
  }
  cleanup()
  cleanupDomOverlays()
  vi.restoreAllMocks()
})

describe('Feedback step ("Found a bug? Have an idea?")', () => {
  it('never shows during first setup, and shows on Home once first setup is finished via Continue', async () => {
    const app = await mountRealApp({
      onboarded: false,
      withAccount: false,
      prepare: (f) => {
        f.signinHandle = 'zz_feedback_yt'
      }
    })

    expect(screen.getByRole('button', { name: /^skip$/i })).toBeTruthy()
    await expectStepAbsentFor(WAIT_QUIET_MS)

    await app.user.click(screen.getByRole('button', { name: /youtube/i }))
    const continueBtn = await screen.findByRole('button', { name: /^continue$/i }, { timeout: 3000 })
    expect(queryDeepText(STEP_TITLE)).toBeNull()

    await app.user.click(continueBtn)
    await settle(80)
    expect(tab('Home')?.getAttribute('aria-current')).toBe('page')

    await waitForStep()
    expect(queryDeepButton(/^Got It$/i)).not.toBeNull()
    expect(queryDeepButton(/^Send Feedback$/i)).not.toBeNull()
  }, 15_000)

  it('never shows during first setup, and shows in Studio once first setup is skipped via Skip', async () => {
    const app = await mountRealApp({ onboarded: false, withAccount: false })

    const skipBtn = screen.getByRole('button', { name: /^skip$/i })
    await expectStepAbsentFor(WAIT_QUIET_MS)

    await app.user.click(skipBtn)
    await settle(80)
    expect(tab('Studio')?.getAttribute('aria-current')).toBe('page')

    await waitForStep()
    expect(queryDeepButton(/^Got It$/i)).not.toBeNull()
    expect(queryDeepButton(/^Send Feedback$/i)).not.toBeNull()
  }, 15_000)

  it('"Got It" closes the step for good and it never returns after navigation or restart with the same storage', async () => {
    const app = await mountRealApp({ onboarded: true, withAccount: true })

    await waitForStep()
    const gotIt = queryDeepButton(/^Got It$/i)
    expect(gotIt).not.toBeNull()
    fireEvent.click(gotIt!)
    await waitFor(() => expect(queryDeepText(STEP_TITLE)).toBeNull())

    await goTab(app.user, 'Studio')
    await expectStepAbsentFor(600)
    await goTab(app.user, 'Home')
    await expectStepAbsentFor(600)

    await app.restart()
    await expectStepAbsentFor(WAIT_QUIET_MS)
    await goTab(app.user, 'Studio')
    await expectStepAbsentFor(800)
  }, 15_000)

  it('"Send Feedback" closes the step for good, opens the report page, and never returns after restart', async () => {
    const app = await mountRealApp({ onboarded: true, withAccount: true })

    await waitForStep()
    const sendBtn = queryDeepButton(/^Send Feedback$/i)
    expect(sendBtn).not.toBeNull()
    fireEvent.click(sendBtn!)

    await waitFor(() => expect(queryDeepText(STEP_TITLE)).toBeNull())
    await waitFor(() => {
      const hasReportForm =
        Boolean(queryDeepElement('textarea')) ||
        Boolean(queryDeepButton(/^Send$|Send report|Submit/i))
      expect(hasReportForm).toBe(true)
    })

    expect(window.PublikReport.closeReport()).toBe(true)
    await expectStepAbsentFor(800)

    await app.restart()
    await expectStepAbsentFor(WAIT_QUIET_MS)
  }, 15_000)

  it('never shows when the window has no focus, and shows once the window regains focus', async () => {
    const app = await mountRealApp({
      onboarded: true,
      withAccount: true,
      initialFocused: false
    })

    await expectStepAbsentFor(WAIT_QUIET_MS)

    app.setFocused(true)
    await waitForStep()
  }, 15_000)

  it('never shows during an active video run in Studio, and shows once the video run ends', async () => {
    let finishRun!: () => void
    const app = await mountRealApp({
      onboarded: true,
      withAccount: true,
      initialFocused: false,
      prepare: (f) => {
        f.answers['run_job'] = () =>
          new Promise<null>((resolve) => {
            finishRun = () => resolve(null)
          })
      }
    })

    await goTab(app.user, 'Studio')
    const urlInput = screen.getByPlaceholderText(/youtube|video|url|link|paste/i)
    await app.user.type(urlInput, 'https://youtube.com/watch?v=dQw4w9WgXcQ')
    await app.user.click(screen.getByRole('button', { name: /make clips|start|run/i }))
    await settle(60)

    await app.emitTauriEvent('pipeline-event', {
      event: 'stage_start',
      run: true,
      stage: 'ingest',
      duration_sec: 300
    })

    app.setFocused(true)
    await expectStepAbsentFor(WAIT_QUIET_MS)

    await app.emitTauriEvent('pipeline-event', {
      event: 'result',
      run: true,
      ok: true,
      job_id: 'job-feedback-1'
    })
    finishRun()
    await settle(80)

    await waitForStep()
  }, 15_000)

  it('never shows while another dialog is open, and shows later once that dialog closes', async () => {
    const app = await mountRealApp({
      onboarded: true,
      withAccount: true,
      initialFocused: false
    })

    const addBtn =
      screen.queryByRole('button', { name: /Add account|Connect/i }) ??
      screen.getByRole('button', { name: /^Settings$/i })
    await app.user.click(addBtn)
    await settle(60)

    let openDlg = queryOpenDialog()
    if (!openDlg) {
      await goTab(app.user, 'Home')
      const accRow = document.querySelector<HTMLElement>('[data-account-id="acc1"]')
      if (accRow) await app.user.click(accRow)
      await settle(60)
      openDlg = queryOpenDialog()
    }
    expect(openDlg).not.toBeNull()

    app.setFocused(true)
    await expectStepAbsentFor(WAIT_QUIET_MS)

    fireEvent.keyDown(document, { key: 'Escape' })
    await settle(80)
    if (queryOpenDialog()) {
      const closeBtn = screen.queryByRole('button', { name: /^Close$|^Cancel$|^Done$/i })
      if (closeBtn) await app.user.click(closeBtn)
    }
    await waitFor(() => expect(queryOpenDialog()).toBeNull())

    await waitForStep()
  }, 15_000)

  it('never shows while the quit question is open, and shows once the quit question is dismissed', async () => {
    const app = await mountRealApp({
      onboarded: true,
      withAccount: true,
      initialFocused: false
    })

    await app.emitTauriEvent('confirm-quit', {})
    await settle(80)

    app.setFocused(true)
    const quitDialog = queryOpenDialog()
    expect(quitDialog).not.toBeNull()
    await expectStepAbsentFor(WAIT_QUIET_MS)

    const stayBtn =
      screen.queryByRole('button', { name: /Stay|Keep|Cancel|No/i }) ??
      screen.queryByRole('button', { name: /^Close$/i })
    if (stayBtn) {
      await app.user.click(stayBtn)
    } else {
      fireEvent.keyDown(document, { key: 'Escape' })
    }
    await waitFor(() => expect(queryOpenDialog()).toBeNull())

    await waitForStep()
  }, 15_000)

  it('someone who already saw the step never sees it again on Home or Studio', async () => {
    const first = await mountRealApp({
      onboarded: true,
      withAccount: true,
      initialFocused: false
    })
    await window.PublikReport.stepSeen()
    first.unmount()
    cleanup()
    cleanupDomOverlays()

    const app = await mountRealApp({
      onboarded: true,
      withAccount: true,
      initialFocused: true,
      preserveStorage: true
    })

    await expectStepAbsentFor(WAIT_QUIET_MS)
    await goTab(app.user, 'Studio')
    await expectStepAbsentFor(800)
    await goTab(app.user, 'Home')
    await expectStepAbsentFor(800)
  }, 15_000)

  it('does not show on non-Home/Studio tabs (Clips/Campaigns) and shows once returning to Home or Studio', async () => {
    const app = await mountRealApp({
      onboarded: true,
      withAccount: true,
      initialFocused: false
    })

    await goTab(app.user, 'Clips')
    app.setFocused(true)
    await expectStepAbsentFor(WAIT_QUIET_MS)

    await goTab(app.user, 'Campaigns')
    await expectStepAbsentFor(800)

    await goTab(app.user, 'Home')
    await waitForStep()
  }, 15_000)
})
