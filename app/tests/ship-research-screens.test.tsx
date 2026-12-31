// @vitest-environment jsdom
/**
 * Rendered-screen tests for ship-research (SR1, SR2, SR4, SR5, SR6, and PublikNotice),
 * written strictly from PLAN.md section B and the agreed UI interface. Checks what the
 * person actually sees in the rendered DOM rather than internal state.
 */
import { act, cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import * as fc from 'fast-check'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

type Listener = (ev: { payload: Record<string, unknown> }) => void
const listeners = new Map<string, Listener[]>()

vi.mock('../src/api', async o => ({ ...(await o<object>()), api: (await import('./fakes')).fakeApi }))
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
const openUrlMock = vi.fn(async (_u: string) => {})
vi.mock('@tauri-apps/plugin-opener', () => ({
  openUrl: (u: string) => openUrlMock(u)
}))

import App from '../src/App'
import Review from '../src/components/Review'
import PublikNotice from '../src/components/PublikNotice'
import type { JobResults } from '../src/types'
import { answers, bot, calls, resetFakes } from './fakes'

type StepId = 'research' | 'moments' | 'editing' | 'finishing'
type StepState = 'waiting' | 'running' | 'done' | 'skipped' | 'failed'

interface BriefRef {
  id: string
  platform: string
  url: string
  author: string | null
  views: number | null
  likes: number | null
  published_at: string | null
  duration_seconds: number | null
}

interface ClipResearchBasis {
  references: BriefRef[]
  reasons: string[]
  summary: string
}

const REF_1: BriefRef = {
  id: 'r1',
  platform: 'instagram',
  url: 'https://www.instagram.com/reel/study_r1/',
  author: 'desk_creator_1',
  views: 124500,
  likes: 9100,
  published_at: '2026-12-20T12:00:00Z',
  duration_seconds: 24
}

const REF_2: BriefRef = {
  id: 'r2',
  platform: 'tiktok',
  url: 'https://www.tiktok.com/@study_creator_2/video/7400001',
  author: 'study_creator_2',
  views: 210000,
  likes: 15400,
  published_at: '2026-12-21T15:30:00Z',
  duration_seconds: 31
}

const REF_3_UNUSED: BriefRef = {
  id: 'r3',
  platform: 'instagram',
  url: 'https://www.instagram.com/reel/unused_ref_r3/',
  author: 'unused_creator_3',
  views: 88000,
  likes: 4200,
  published_at: '2026-12-22T08:00:00Z',
  duration_seconds: 19
}

const SAMPLE_BRIEF = {
  schema: 'research/1',
  summary: 'Short timer openers with tight cuts hold attention.',
  hooks: [{ text: 'Start on the timer hitting zero', why: 'Immediate motion', refs: ['r1', 'r2'] }],
  formats: [{ name: 'Desk POV', how: 'Overhead hands plus notes', refs: ['r2'] }],
  length_seconds: { min: 18, max: 36, refs: ['r1'] },
  editing: [{ rule: 'Cut pauses over half a second', refs: ['r1'] }],
  look_for: [{ moment: 'Notes reveal', refs: ['r1'] }],
  avoid: [{ what: 'Static title screen', refs: ['r2', 'r3'] }],
  references: [REF_1, REF_2, REF_3_UNUSED]
}

const SAMPLE_BASIS: ClipResearchBasis = {
  references: [REF_1, REF_2],
  reasons: ['Start on the timer hitting zero'],
  summary: 'Matched short timer opener from recent desk study clips.'
}

function pushPipelineEvent(payload: Record<string, unknown>) {
  const cbs = listeners.get('pipeline-event') ?? []
  act(() => {
    for (const cb of cbs) cb({ payload })
  })
}

async function mountStudioApp() {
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
  await act(async () => {
    await new Promise(r => setTimeout(r, 40))
  })
  return view
}

async function startFakeJob(user: ReturnType<typeof userEvent.setup>, source = '/tmp/demo.mp4') {
  const input = screen.getByPlaceholderText(/paste a video link or drop a file/i)
  await user.clear(input)
  await user.type(input, source)
  const btn = screen.getByRole('button', { name: /make clips/i })
  await user.click(btn)
  pushPipelineEvent({ event: 'job', job_id: 'job-001', dir: '/tmp/job-001' })
}

function getAllSteps(): HTMLLIElement[] {
  return Array.from(document.querySelectorAll<HTMLLIElement>('li[data-step]'))
}

function getStep(step: StepId): HTMLLIElement {
  const el = document.querySelector<HTMLLIElement>(`li[data-step="${step}"]`)
  expect(el, `missing li[data-step="${step}"]`).not.toBeNull()
  return el!
}

function getStepState(step: StepId): string {
  const el = getStep(step)
  return el.getAttribute('data-step-state') ?? ''
}

function getStepLabel(step: StepId): string {
  const el = getStep(step)
  const label = el.querySelector('.sr-label')
  expect(label, `missing .sr-label inside li[data-step="${step}"]`).not.toBeNull()
  return (label!.textContent ?? '').trim()
}

function getStepDetailText(step: StepId): string {
  const el = getStep(step)
  const clone = el.cloneNode(true) as HTMLElement
  for (const node of Array.from(clone.querySelectorAll('.sr-label'))) {
    node.remove()
  }
  return (clone.textContent ?? '').replace(/\s+/g, ' ').trim()
}

function expectStepsExact(expected: Record<StepId, { state: StepState; label: string }>) {
  const order: StepId[] = ['research', 'moments', 'editing', 'finishing']
  const items = getAllSteps()
  expect(items.map(li => li.getAttribute('data-step'))).toEqual(order)
  for (const id of order) {
    expect(getStepState(id), `step "${id}" state`).toBe(expected[id].state)
    expect(getStepLabel(id), `step "${id}" label`).toBe(expected[id].label)
  }
}

function findTopUpControl(container: HTMLElement, topUpUrl?: string): HTMLElement | null {
  if (topUpUrl) {
    const byHref = container.querySelector<HTMLAnchorElement>(`a[href="${topUpUrl}"]`)
    if (byHref) return byHref
  }
  return (
    screen.queryByRole('link', { name: /top up|add .*credit|wallet|buy credit/i }) ??
    screen.queryByRole('button', { name: /top up|add .*credit|wallet|buy credit/i })
  )
}

function makeResults(
  options: {
    research?: unknown
    scoreBasis?: ClipResearchBasis | null
    renderBasis?: ClipResearchBasis | null
  } = {}
): JobResults & Record<string, unknown> {
  const scoreClip: Record<string, unknown> = {
    start: 0,
    end: 24,
    score: 88,
    best_platform: 'instagram',
    platform_scores: { instagram: 88, tiktok: 84 },
    subscores: { hook: 9 },
    adjustments: [],
    signals_fired: ['hook'],
    signals_missing: [],
    confidence: 'high',
    summary: 'Timer hits zero and notes appear.',
    arousal_pct: 75,
    heatmap_pct: null,
    curve_score: 0.8,
    music: null
  }
  if (options.scoreBasis !== undefined) {
    scoreClip.research_basis = options.scoreBasis
  }

  const renderOutput: Record<string, unknown> = {
    clip: 0,
    path: '/tmp/clip0.mp4',
    score: 88,
    best_platform: 'instagram',
    duration: 24,
    words: 40,
    event_tags: 1
  }
  if (options.renderBasis !== undefined) {
    renderOutput.research_basis = options.renderBasis
  }

  return {
    job_id: 'job-review-1',
    dir: '/tmp/job-review-1',
    ingest: {
      title: 'Study Timer Clip',
      heatmap: null,
      probe: { duration_sec: 120, width: 1920, height: 1080 }
    },
    score: {
      llm_mode: 'publik',
      model: 'publik-vision',
      scored_count: 1,
      clips: [scoreClip]
    },
    render: {
      outputs: [renderOutput],
      emoji_ok: true,
      caption_preset: 'classic'
    },
    events: null,
    candidates: null,
    ...(options.research !== undefined ? { research: options.research } : {})
  } as unknown as JobResults & Record<string, unknown>
}

beforeEach(() => {
  listeners.clear()
  resetFakes()
  openUrlMock.mockClear()
  localStorage.clear()
})

afterEach(() => {
  cleanup()
})

describe('SR4: Four rendered progress steps in exact order, truthful status only', () => {
  it('renders the four li[data-step] items in exact order with exact states and labels through research -> moments', async () => {
    const user = userEvent.setup()
    await mountStudioApp()
    await startFakeJob(user)

    pushPipelineEvent({ event: 'progress', stage: 'ingest', fraction: 1, message: 'Ingested' })
    pushPipelineEvent({ event: 'progress', stage: 'asr', fraction: 1, message: 'Transcribed' })
    pushPipelineEvent({
      event: 'progress',
      stage: 'research',
      fraction: 0.4,
      status: 'running',
      message: 'Searching Instagram and TikTok',
      has_brief: false,
      ref_count: 0,
      summary: ''
    })

    expectStepsExact({
      research: { state: 'running', label: 'Researching what works' },
      moments: { state: 'waiting', label: 'Finding the best moments' },
      editing: { state: 'waiting', label: 'Editing' },
      finishing: { state: 'waiting', label: 'Finishing' }
    })

    // Complete research with a brief -> step 3 must switch to "Editing from the research".
    pushPipelineEvent({
      event: 'progress',
      stage: 'research',
      fraction: 1,
      status: 'done',
      has_brief: true,
      ref_count: 2,
      summary: SAMPLE_BRIEF.summary,
      message: 'Research complete'
    })

    expectStepsExact({
      research: { state: 'done', label: 'Researching what works' },
      moments: { state: 'waiting', label: 'Finding the best moments' },
      editing: { state: 'waiting', label: 'Editing from the research' },
      finishing: { state: 'waiting', label: 'Finishing' }
    })

    // Later stage starts running -> research stays done, moments becomes running.
    pushPipelineEvent({
      event: 'progress',
      stage: 'score',
      fraction: 0.5,
      status: 'running',
      message: 'Scoring candidate moments'
    })

    expectStepsExact({
      research: { state: 'done', label: 'Researching what works' },
      moments: { state: 'running', label: 'Finding the best moments' },
      editing: { state: 'waiting', label: 'Editing from the research' },
      finishing: { state: 'waiting', label: 'Finishing' }
    })
  })

  it('keeps "Editing" (not "Editing from the research") when research finishes without a brief', async () => {
    const user = userEvent.setup()
    await mountStudioApp()
    await startFakeJob(user)

    pushPipelineEvent({
      event: 'progress',
      stage: 'research',
      fraction: 1,
      status: 'done',
      has_brief: false,
      ref_count: 0,
      summary: '',
      message: 'No brief saved'
    })

    expectStepsExact({
      research: { state: 'done', label: 'Researching what works' },
      moments: { state: 'waiting', label: 'Finding the best moments' },
      editing: { state: 'waiting', label: 'Editing' },
      finishing: { state: 'waiting', label: 'Finishing' }
    })
  })

  it('SR4: failed research with fraction 1 stays failed even when a later stage is running', async () => {
    const user = userEvent.setup()
    await mountStudioApp()
    await startFakeJob(user)

    pushPipelineEvent({
      event: 'progress',
      stage: 'research',
      fraction: 1,
      status: 'failed',
      reason: 'server_error',
      http_status: 500,
      has_brief: false,
      ref_count: 0,
      summary: '',
      message: ''
    })

    expectStepsExact({
      research: { state: 'failed', label: 'Researching what works' },
      moments: { state: 'waiting', label: 'Finding the best moments' },
      editing: { state: 'waiting', label: 'Editing' },
      finishing: { state: 'waiting', label: 'Finishing' }
    })

    const detail = getStepDetailText('research')
    expect(detail.length).toBeGreaterThan(5)
    expect(detail).not.toContain('server_error')

    // Later stage starts -> research must stay failed, never flipped to done.
    pushPipelineEvent({
      event: 'progress',
      stage: 'score',
      fraction: 0.4,
      status: 'running',
      message: 'Finding moments'
    })

    expectStepsExact({
      research: { state: 'failed', label: 'Researching what works' },
      moments: { state: 'running', label: 'Finding the best moments' },
      editing: { state: 'waiting', label: 'Editing' },
      finishing: { state: 'waiting', label: 'Finishing' }
    })
  })

  it('SR4 shows a failed export even after finishing reached 100 percent', async () => {
    const user = userEvent.setup()
    await mountStudioApp()
    await startFakeJob(user)

    pushPipelineEvent({ event: 'progress', stage: 'render', fraction: 1, message: 'Wrote the clips' })
    expect(getStepState('finishing')).toBe('done')

    pushPipelineEvent({ event: 'result', ok: false, error: 'render: Could not publish the clips.' })
    expect(getStepState('finishing')).toBe('failed')
    expect(getStepState('editing')).toBe('waiting')
  })

  it('SR4 property: across arbitrary partial, skipped, or failed progress event streams (including fraction 1), no unrun step is ever shown as done', async () => {
    const scenarioArb = fc.record({
      researchEnd: fc.constantFrom<'none' | 'running' | 'done' | 'skipped' | 'failed'>('none', 'running', 'done', 'skipped', 'failed'),
      researchFraction: fc.constantFrom(0.5, 1),
      momentsEnd: fc.constantFrom<'none' | 'running' | 'done' | 'failed'>('none', 'running', 'done', 'failed'),
      editEnd: fc.constantFrom<'none' | 'running' | 'done' | 'failed'>('none', 'running', 'done', 'failed'),
      finishEnd: fc.constantFrom<'none' | 'running' | 'done' | 'failed'>('none', 'running', 'done', 'failed')
    })

    await fc.assert(
      fc.asyncProperty(scenarioArb, async sc => {
        cleanup()
        listeners.clear()
        resetFakes()
        localStorage.clear()

        const user = userEvent.setup()
        await mountStudioApp()
        await startFakeJob(user)

        if (sc.researchEnd !== 'none') {
          const reason =
            sc.researchEnd === 'skipped'
              ? 'timeout'
              : sc.researchEnd === 'failed'
                ? 'server_error'
                : undefined
          pushPipelineEvent({
            event: 'progress',
            stage: 'research',
            fraction: sc.researchEnd === 'done' ? 1 : sc.researchFraction,
            status: sc.researchEnd,
            ...(reason ? { reason } : {}),
            has_brief: sc.researchEnd === 'done',
            ref_count: sc.researchEnd === 'done' ? 2 : 0,
            summary: sc.researchEnd === 'done' ? SAMPLE_BRIEF.summary : '',
            message: ''
          })
        }
        if (sc.momentsEnd !== 'none') {
          pushPipelineEvent({
            event: 'progress',
            stage: 'score',
            fraction: sc.momentsEnd === 'done' ? 1 : 0.5,
            status: sc.momentsEnd,
            message: 'Scoring moments'
          })
        }
        if (sc.editEnd !== 'none') {
          pushPipelineEvent({
            event: 'progress',
            stage: 'camera',
            fraction: sc.editEnd === 'done' ? 1 : 0.5,
            status: sc.editEnd,
            message: 'Editing'
          })
        }
        if (sc.finishEnd !== 'none') {
          pushPipelineEvent({
            event: 'progress',
            stage: 'render',
            fraction: sc.finishEnd === 'done' ? 1 : 0.5,
            status: sc.finishEnd,
            message: 'Rendering'
          })
        }

        const validStates = new Set<string>(['waiting', 'running', 'done', 'skipped', 'failed'])
        expect(getAllSteps().map(li => li.getAttribute('data-step'))).toEqual(['research', 'moments', 'editing', 'finishing'])
        expect(getStepLabel('research')).toBe('Researching what works')
        expect(getStepLabel('moments')).toBe('Finding the best moments')
        expect(getStepLabel('editing')).toBe(sc.researchEnd === 'done' ? 'Editing from the research' : 'Editing')
        expect(getStepLabel('finishing')).toBe('Finishing')

        for (const id of ['research', 'moments', 'editing', 'finishing'] as const) {
          expect(validStates.has(getStepState(id))).toBe(true)
        }

        if (sc.researchEnd !== 'done') {
          expect(getStepState('research')).not.toBe('done')
          expect(getStepState('research')).toBe(sc.researchEnd === 'none' ? 'waiting' : sc.researchEnd)
        }
        if (sc.momentsEnd !== 'done') expect(getStepState('moments')).not.toBe('done')
        if (sc.editEnd !== 'done') expect(getStepState('editing')).not.toBe('done')
        if (sc.finishEnd !== 'done') expect(getStepState('finishing')).not.toBe('done')
      }),
      { seed: 20261225, numRuns: 16 }
    )
  })
})

describe('SR1 and SR2: Every research reason code rendered with plain sentence, exact state, and top-up ONLY on no_credit (402)', () => {
  // UX61: unified AI names (Publik API, Claude Code, Gemini key, Local Ollama)
  it.each([
    ['claude', 'Claude Code'],
    ['gemini', 'Gemini key'],
    ['ollama', 'Local Ollama']
  ] as const)('SR1 rendered: %s with reason="own_engine" shows plain sentence, skipped state, and "Editing"', async (_engine, chipLabel) => {
    const user = userEvent.setup()
    const { container } = await mountStudioApp()

    const chip = screen.getByRole('button', { name: chipLabel })
    await user.click(chip)
    await startFakeJob(user)

    pushPipelineEvent({
      event: 'progress',
      stage: 'research',
      fraction: 1,
      status: 'skipped',
      reason: 'own_engine',
      has_brief: false,
      ref_count: 0,
      summary: '',
      message: ''
    })

    expectStepsExact({
      research: { state: 'skipped', label: 'Researching what works' },
      moments: { state: 'waiting', label: 'Finding the best moments' },
      editing: { state: 'waiting', label: 'Editing' },
      finishing: { state: 'waiting', label: 'Finishing' }
    })

    const detail = getStepDetailText('research')
    expect(detail).toMatch(/Research needs Publik API/i)
    expect(detail).not.toContain('own_engine')
    expect(findTopUpControl(container)).toBeNull()
  })

  const REASON_CASES: Array<{
    reason: string
    httpStatus?: number
    topUpUrl?: string
    expectedState: StepState
  }> = [
    { reason: 'own_engine', expectedState: 'skipped' },
    { reason: 'no_credit', httpStatus: 402, topUpUrl: 'https://publikhq.com/wallet?topup=1', expectedState: 'skipped' },
    { reason: 'not_deployed', httpStatus: 404, expectedState: 'skipped' },
    { reason: 'service_unavailable', httpStatus: 503, expectedState: 'skipped' },
    { reason: 'server_error', httpStatus: 500, expectedState: 'skipped' },
    { reason: 'timeout', expectedState: 'skipped' },
    { reason: 'not_enough_evidence', expectedState: 'skipped' },
    { reason: 'invalid_brief', expectedState: 'skipped' },
    { reason: 'no_credential', expectedState: 'skipped' },
    { reason: 'auth_error', expectedState: 'skipped' }
  ]

  it.each(REASON_CASES)(
    'SR2 rendered: reason="$reason" renders a plain sentence (never raw code), stays "$expectedState" at fraction 1 and while a later stage runs',
    async ({ reason, httpStatus, topUpUrl, expectedState }) => {
      const user = userEvent.setup()
      const { container } = await mountStudioApp()
      await startFakeJob(user)

      // Send the agreed research progress event with fraction: 1 and NO "code" field.
      pushPipelineEvent({
        event: 'progress',
        stage: 'research',
        fraction: 1,
        status: expectedState,
        reason,
        ...(httpStatus !== undefined ? { http_status: httpStatus } : {}),
        ...(topUpUrl ? { top_up_url: topUpUrl } : {}),
        has_brief: false,
        ref_count: 0,
        summary: '',
        message: ''
      })

      expectStepsExact({
        research: { state: expectedState, label: 'Researching what works' },
        moments: { state: 'waiting', label: 'Finding the best moments' },
        editing: { state: 'waiting', label: 'Editing' },
        finishing: { state: 'waiting', label: 'Finishing' }
      })

      // Plain human sentence is rendered from reason, never the raw snake_case code or bare token.
      const detail = getStepDetailText('research')
      expect(detail.length, `expected plain sentence for reason=${reason}`).toBeGreaterThan(5)
      if (reason.includes('_')) {
        expect(detail, `raw code "${reason}" leaked into rendered DOM`).not.toContain(reason)
        expect(container.textContent ?? '').not.toContain(reason)
      } else {
        expect(detail.toLowerCase()).not.toBe(reason)
        expect(detail.split(/\s+/).length).toBeGreaterThanOrEqual(2)
      }

      // Only no_credit (402) shows a top-up link/button.
      const topUpEl = findTopUpControl(container, topUpUrl)
      if (reason === 'no_credit') {
        expect(topUpEl, 'expected top-up link for no_credit (402)').not.toBeNull()
      } else {
        expect(topUpEl, `unexpected top-up link rendered for reason=${reason}`).toBeNull()
      }

      // Now a later stage already runs -> research must STAY skipped (never turned into done),
      // moments becomes running, and editing remains "Editing".
      pushPipelineEvent({
        event: 'progress',
        stage: 'score',
        fraction: 0.35,
        status: 'running',
        message: 'Finding moments'
      })

      expectStepsExact({
        research: { state: expectedState, label: 'Researching what works' },
        moments: { state: 'running', label: 'Finding the best moments' },
        editing: { state: 'waiting', label: 'Editing' },
        finishing: { state: 'waiting', label: 'Finishing' }
      })
    }
  )
})

const FAKE_EDIT_CONTEXT = {
  ok: true,
  window: { start: 0, end: 24 },
  media_path: '/tmp/clip0.mp4',
  probe: { width: 1920, height: 1080 },
  trajectory: null,
  edit: {
    start: 0,
    end: 24,
    caption_preset: 'classic',
    camera_mode: 'auto',
    remove_dead_space: false,
    disabled_cuts: [],
    overlays: [],
    audio: []
  },
  words: [
    { word: 'Start', start: 0, end: 0.4 },
    { word: 'timer', start: 0.5, end: 0.9 }
  ],
  rms: [0.3, 0.4, 0.5],
  rms_grid: 0.5,
  events: [],
  auto_cuts: [],
  run_caption_preset: 'classic',
  has_saved_edit: false,
  rendered_path: '/tmp/clip0.mp4',
  render_current: true
}

async function mountReview(results: JobResults & Record<string, unknown>) {
  answers.edit_tool = FAKE_EDIT_CONTEXT
  answers.audioList = { ok: true, items: [] }
  const view = render(<Review results={results} backTo="studio" onBack={() => {}} onRestyle={() => {}} />)
  await act(async () => {
    await new Promise(r => setTimeout(r, 40))
  })
  return view
}

async function collectClipRefUrls(container: HTMLElement): Promise<string[]> {
  const urls: string[] = []
  for (const a of Array.from(container.querySelectorAll<HTMLAnchorElement>('a[href]'))) {
    const raw = a.getAttribute('href') ?? ''
    if (raw) urls.push(raw)
  }
  const user = userEvent.setup()
  bot.open.mockClear()
  openUrlMock.mockClear()
  const refButtons = Array.from(container.querySelectorAll<HTMLButtonElement>('button')).filter(b =>
    /instagram|tiktok|desk_creator|study_creator|unused_creator|evil_|ref|reel|video/i.test(
      `${b.textContent ?? ''} ${b.getAttribute('aria-label') ?? ''} ${b.getAttribute('title') ?? ''}`
    )
  )
  for (const b of refButtons) {
    await user.click(b)
  }
  for (const call of bot.open.mock.calls) {
    if (typeof call[0] === 'string') urls.push(call[0])
  }
  for (const call of openUrlMock.mock.calls) {
    if (typeof call[0] === 'string') urls.push(call[0])
  }
  return urls
}

describe('SR5 and SR6: Finished clip rendered references from clip.research_basis and link safety', () => {
  it('SR5 rendered: finished clip shows ONLY references from clip research_basis (never unused brief refs or whole brief)', async () => {
    const results = makeResults({
      research: { status: 'done', brief: SAMPLE_BRIEF },
      scoreBasis: SAMPLE_BASIS,
      renderBasis: SAMPLE_BASIS
    })
    const { container } = await mountReview(results)

    const links = await collectClipRefUrls(container)
    const diag = `calls=${calls.join(',')} buttons=${Array.from(container.querySelectorAll('button')).map(b => b.textContent?.trim()).join('|')} text=${(container.textContent ?? '').slice(0, 300)}`
    expect(links, diag).toContain(REF_1.url)
    expect(links, diag).toContain(REF_2.url)
    // Unused reference r3 from the whole brief must NOT appear on the clip.
    expect(links).not.toContain(REF_3_UNUSED.url)
    expect(container.textContent ?? '').not.toContain('unused_creator_3')
    // Whole brief sections not in research_basis must not be dumped onto the clip.
    expect(container.textContent ?? '').not.toContain('Static title screen')
    expect(container.textContent ?? '').not.toContain('Cut pauses over half a second')
  })

  it('SR5 rendered: works when research_basis is only on score clip or only on render output', async () => {
    // Score clip only
    {
      const results = makeResults({
        research: { status: 'done', brief: SAMPLE_BRIEF },
        scoreBasis: { references: [REF_1], reasons: ['Hook match'], summary: 'Used r1.' }
      })
      const { container } = await mountReview(results)
      const links = await collectClipRefUrls(container)
      expect(links).toContain(REF_1.url)
      expect(links).not.toContain(REF_2.url)
      expect(links).not.toContain(REF_3_UNUSED.url)
    }

    cleanup()

    // Render output only
    {
      const results = makeResults({
        research: { status: 'done', brief: SAMPLE_BRIEF },
        renderBasis: { references: [REF_2], reasons: ['Format match'], summary: 'Used r2.' }
      })
      const { container } = await mountReview(results)
      const links = await collectClipRefUrls(container)
      expect(links).toContain(REF_2.url)
      expect(links).not.toContain(REF_1.url)
      expect(links).not.toContain(REF_3_UNUSED.url)
    }
  })

  it('SR5 rendered: when clip has no research_basis or empty references, the references section is completely absent', async () => {
    const cases = [
      { research: null, scoreBasis: undefined, renderBasis: undefined },
      { research: { status: 'skipped', brief: null }, scoreBasis: null, renderBasis: null },
      { research: { status: 'done', brief: SAMPLE_BRIEF }, scoreBasis: null, renderBasis: null },
      {
        research: { status: 'done', brief: SAMPLE_BRIEF },
        scoreBasis: { references: [], reasons: [], summary: '' },
        renderBasis: { references: [], reasons: [], summary: '' }
      }
    ]
    for (const c of cases) {
      cleanup()
      const results = makeResults(c)
      const { container } = await mountReview(results)

      expect(screen.queryByText(/references used|inspired by|research references/i)).toBeNull()
      const links = (await collectClipRefUrls(container)).filter(u => /instagram\.com|tiktok\.com/.test(u))
      expect(links).toEqual([])
    }
  })

  it('SR5 + SR6 awkward case: non-https links and html payloads in research_basis are never rendered as unsafe link targets', async () => {
    const unsafeBasis: ClipResearchBasis = {
      summary: '<img src=x onerror=alert(1)> javascript:alert(1)',
      reasons: ['<script>alert(1)</script>'],
      references: [
        REF_1,
        {
          id: 'r_js',
          platform: 'instagram',
          url: 'javascript:alert(1)',
          author: 'evil_js',
          views: 1,
          likes: 1,
          published_at: '2026-12-25T00:00:00Z',
          duration_seconds: 10
        },
        {
          id: 'r_file',
          platform: 'tiktok',
          url: 'file:///etc/passwd',
          author: 'evil_file',
          views: 1,
          likes: 1,
          published_at: '2026-12-25T00:00:00Z',
          duration_seconds: 10
        },
        {
          id: 'r_http',
          platform: 'instagram',
          url: 'http://insecure.example/reel/1',
          author: 'evil_http',
          views: 1,
          likes: 1,
          published_at: '2026-12-25T00:00:00Z',
          duration_seconds: 10
        }
      ]
    }
    const results = makeResults({
      research: { status: 'done', brief: SAMPLE_BRIEF },
      scoreBasis: unsafeBasis,
      renderBasis: unsafeBasis
    })

    const { container } = await mountReview(results)

    const links = await collectClipRefUrls(container)
    for (const u of links) {
      expect(u).toMatch(/^https:\/\//)
      expect(u).not.toContain('javascript:')
      expect(u).not.toContain('file://')
      expect(u).not.toContain('http://insecure.example')
    }
    expect(document.querySelectorAll('img[onerror], script')).toHaveLength(0)
    expect(links).toContain(REF_1.url)
    expect(links).not.toContain(REF_3_UNUSED.url)
  })

  it('SR5 property: for any generated subset of clip research_basis references, rendered links match only valid https refs on that clip and never unused brief refs', async () => {
    const allRefs = [REF_1, REF_2, REF_3_UNUSED]
    const subsetArb = fc.subarray(allRefs, { minLength: 0, maxLength: 3 })

    await fc.assert(
      fc.asyncProperty(subsetArb, async chosenRefs => {
        cleanup()
        const basis: ClipResearchBasis = {
          references: chosenRefs,
          reasons: chosenRefs.length > 0 ? ['Matched hook'] : [],
          summary: chosenRefs.length > 0 ? 'Clip basis' : ''
        }
        const results = makeResults({
          research: { status: 'done', brief: SAMPLE_BRIEF },
          scoreBasis: basis,
          renderBasis: basis
        })
        const { container } = await mountReview(results)

        const chosenUrls = new Set(chosenRefs.map(r => r.url))
        const renderedUrls = new Set(
          (await collectClipRefUrls(container)).filter(u => /instagram\.com|tiktok\.com/.test(u))
        )
        for (const url of renderedUrls) {
          expect(chosenUrls.has(url)).toBe(true)
          expect(url.startsWith('https://')).toBe(true)
        }
        for (const ref of allRefs) {
          if (chosenUrls.has(ref.url)) {
            expect(renderedUrls.has(ref.url)).toBe(true)
          } else {
            expect(renderedUrls.has(ref.url)).toBe(false)
          }
        }
      }),
      { seed: 20261225, numRuns: 16 }
    )
  })
})

describe('PublikNotice: shared notice across onboarding, engine, and step', () => {
  it.each(['onboarding', 'engine', 'step'] as const)(
    'renders truthful copy in where="%s" with zero invented percentages and switches in one click',
    async where => {
      const user = userEvent.setup()
      const onUse = vi.fn()
      const { container } = render(<PublikNotice where={where} onUse={onUse} />)

      const text = container.textContent ?? ''
      expect(text.length).toBeGreaterThan(20)
      // Must explain what Publik API adds: live Instagram + TikTok research and AI with no key to set up.
      expect(text).toMatch(/instagram/i)
      expect(text).toMatch(/tiktok/i)
      expect(text).toMatch(/no key|without .*key/i)
      // Must never invent percentages.
      expect(text).not.toMatch(/\d+\s*%/)
      // Must never use unbacked "best" superlative without reason.
      expect(text).not.toMatch(/\bbest\b/i)
      // Must not falsely mention cloud rendering or file storage where unused.
      expect(text).not.toMatch(/cloud render|file storage/i)

      const button = screen.getByRole('button')
      await user.click(button)
      expect(onUse).toHaveBeenCalledTimes(1)
    }
  )
})
