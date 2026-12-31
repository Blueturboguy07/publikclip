// @vitest-environment jsdom
/**
 * DEL-5 (docs/INVARIANTS.md): deleting a session from Studio asks first,
 * names the session, warns that finished clips in it go too while original
 * videos and Downloads stay, leaves everything alone on Keep/close, deletes
 * the selected session even when another run is active, and reports real
 * errors instead of pretending deletion succeeded.
 */
import { act, cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { JobSummary } from '../src/types'

type Listener = (ev: { payload: Record<string, unknown> }) => void
const listeners = new Map<string, Listener[]>()

const askMock = vi.fn<(...args: unknown[]) => Promise<boolean>>()
const messageMock = vi.fn<(...args: unknown[]) => Promise<void>>()

let storedJobs: JobSummary[] = []
let deleteCalls: string[] = []
let deleteError: string | null = null

vi.mock('@tauri-apps/plugin-dialog', () => ({
  ask: (...args: unknown[]) => askMock(...args),
  message: (...args: unknown[]) => messageMock(...args),
  open: vi.fn(async () => null)
}))

vi.mock('../src/api', async orig => {
  const actual = await orig<object>()
  const { fakeApi } = await import('./fakes')
  const wrapped = new Proxy(fakeApi as Record<string, unknown>, {
    get(target, prop) {
      if (prop === 'listJobs') return async () => storedJobs.map(j => ({ ...j }))
      if (prop === 'deleteJob') {
        return async (jobId: string) => {
          deleteCalls.push(jobId)
          if (deleteError) throw new Error(deleteError)
          storedJobs = storedJobs.filter(j => j.id !== jobId)
        }
      }
      return target[prop as string]
    }
  })
  return { ...actual, api: wrapped }
})

vi.mock('../src/desk/source', async () => {
  const f = await import('./fakes')
  return { readDesk: () => f.bot.read(), openLink: (u: string) => f.bot.open(u) }
})

vi.mock('@tauri-apps/api/event', () => ({
  listen: async (name: string, cb: Listener) => {
    const arr = listeners.get(name) ?? []
    arr.push(cb)
    listeners.set(name, arr)
    return () => {
      const cur = listeners.get(name) ?? []
      listeners.set(name, cur.filter(x => x !== cb))
    }
  }
}))

vi.mock('@tauri-apps/api/window', () => ({
  getCurrentWindow: () => ({ onDragDropEvent: async () => () => {}, listen: async () => () => {} })
}))

vi.mock('@tauri-apps/api/webview', () => ({
  getCurrentWebview: () => ({ onDragDropEvent: async () => () => {} })
}))

import App from '../src/App'
import { answers, bot, resetFakes } from './fakes'

function pushPipelineEvent(payload: Record<string, unknown>) {
  const cbs = listeners.get('pipeline-event') ?? []
  act(() => {
    for (const cb of cbs) cb({ payload })
  })
}

async function settle(ms = 40) {
  await act(async () => {
    await new Promise(r => setTimeout(r, ms))
  })
}

async function mountStudio(jobs: JobSummary[]) {
  storedJobs = jobs.map(j => ({ ...j }))
  bot.read.mockReturnValue(new Promise(() => {}))
  answers.setupState = { has_gemini_key: true, onboarded: true }
  answers.publikStatus = {
    signed_in: true,
    handle: 'creator',
    choice: 'publik',
    provider: 'publik',
    balance_micros: 500_000,
    plan: { kind: 'plan', label: 'Pro' },
    top_up_url: 'https://publikhq.com/wallet'
  }
  const view = render(<App />)
  await settle()
  return view
}

function visibleJobTitles(): string[] {
  return Array.from(document.querySelectorAll('.ed-job-title')).map(el => (el.textContent ?? '').trim())
}

function deleteButtonFor(label: string): HTMLElement {
  return screen.getByRole('button', { name: `Delete ${label}` })
}

beforeEach(() => {
  resetFakes()
  localStorage.clear()
  listeners.clear()
  askMock.mockReset()
  messageMock.mockReset()
  deleteCalls = []
  deleteError = null
  storedJobs = []
})

afterEach(cleanup)

describe('DEL-5 Studio session delete', () => {
  it('DEL-5 Keep or closing the confirmation never calls deleteJob and keeps the session visible', async () => {
    const user = userEvent.setup()
    askMock.mockResolvedValue(false)
    await mountStudio([
      { id: '20261201-101001-abc001', title: 'Podcast with Maya', ingested: true, rendered: true },
      { id: '20261201-101002-abc002', title: 'Second talk', ingested: true, rendered: false }
    ])

    await user.click(deleteButtonFor('Podcast with Maya'))
    await settle()

    expect(askMock).toHaveBeenCalledTimes(1)
    expect(deleteCalls).toEqual([])
    expect(visibleJobTitles()).toEqual(['Podcast with Maya', 'Second talk'])
  })

  it('DEL-5 R3 confirmation names the session title (or "Untitled video" when untitled, never its id) and warns that finished clips go while original video and Downloads stay', async () => {
    const user = userEvent.setup()
    askMock.mockResolvedValue(false)
    await mountStudio([
      { id: '20261201-101001-abc001', title: 'Podcast with Maya', ingested: true, rendered: true },
      { id: '20261201-101040-abc040', title: null, ingested: false, rendered: false }
    ])

    await user.click(deleteButtonFor('Podcast with Maya'))
    await settle()

    const [msgTitled, optsTitled] = askMock.mock.calls[0] as [string, { title?: string; okLabel?: string; cancelLabel?: string }]
    expect(optsTitled.title ?? '').toContain('Podcast with Maya')
    expect(optsTitled.title ?? '').not.toContain('20261201-101001-abc001')
    expect(msgTitled).toMatch(/finished clips/i)
    expect(msgTitled).toMatch(/original video/i)
    expect(msgTitled).toMatch(/downloads/i)
    expect(optsTitled.okLabel).toBe('Delete')
    expect(optsTitled.cancelLabel).toBe('Keep')

    // R3: a job without a file or title is shown as "Untitled video", never its number
    await user.click(deleteButtonFor('Untitled video'))
    await settle()

    const [, optsUntitled] = askMock.mock.calls[1] as [string, { title?: string }]
    expect(optsUntitled.title ?? '').toContain('Untitled video') // R3
    expect(optsUntitled.title ?? '').not.toContain('20261201-101040-abc040') // R3
  })

  it('DEL-5 deleting another session while a run is active sends the selected session id and keeps the active run running', async () => {
    const user = userEvent.setup()
    askMock.mockResolvedValue(true)
    await mountStudio([
      { id: '20261201-101001-abc001', title: 'Active talk', ingested: true, rendered: false },
      { id: '20261201-101002-abc002', title: 'Older talk', ingested: true, rendered: true }
    ])

    const input = screen.getByPlaceholderText(/paste a video link or drop a file/i)
    await user.clear(input)
    await user.type(input, '/tmp/active.mp4')
    await user.click(screen.getByRole('button', { name: /make clips/i }))
    pushPipelineEvent({ event: 'job', job_id: '20261201-101001-abc001', dir: '/tmp/job-1' })
    await settle()

    await user.click(deleteButtonFor('Older talk'))
    await settle()

    expect(deleteCalls).toEqual(['20261201-101002-abc002'])
    expect(visibleJobTitles()).toEqual(['Active talk'])
    expect(screen.getByRole('button', { name: /cancel/i })).toBeTruthy()
  })

  it('DEL-5 failed delete shows the real error and keeps the selected session visible', async () => {
    const user = userEvent.setup()
    askMock.mockResolvedValue(true)
    deleteError = 'another app has this folder open'
    await mountStudio([
      { id: '20261201-101001-abc001', title: 'Locked talk', ingested: true, rendered: true }
    ])

    await user.click(deleteButtonFor('Locked talk'))
    await settle()

    expect(deleteCalls).toEqual(['20261201-101001-abc001'])
    expect(messageMock).toHaveBeenCalledTimes(1)
    const [errText, errOpts] = messageMock.mock.calls[0] as [string, { kind?: string }]
    expect(errText).toContain('another app has this folder open')
    expect(errText.toLowerCase()).not.toContain('deleted')
    expect(errOpts?.kind).toBe('error')
    expect(visibleJobTitles()).toEqual(['Locked talk'])
  })

  it('DEL-5 confirmed delete removes the selected session from Recent jobs', async () => {
    const user = userEvent.setup()
    askMock.mockResolvedValue(true)
    await mountStudio([
      { id: '20261201-101001-abc001', title: 'Remove me', ingested: true, rendered: true },
      { id: '20261201-101002-abc002', title: 'Keep me', ingested: true, rendered: true }
    ])

    await user.click(deleteButtonFor('Remove me'))
    await settle()

    expect(deleteCalls).toEqual(['20261201-101001-abc001'])
    expect(messageMock).not.toHaveBeenCalled()
    expect(visibleJobTitles()).toEqual(['Keep me'])
  })
})
