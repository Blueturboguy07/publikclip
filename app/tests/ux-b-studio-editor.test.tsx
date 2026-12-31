// @vitest-environment jsdom
// UX61 to UX65, R3, R6, R7: Studio remembered choices & unified AI names, clean Steps metadata,
// no duplicate IG/Meta API button in Review, Send to bot & Post tab (caption/post-now) in ClipEditor,
// editor keyboard shortcuts (and suppression while typing in text fields), Preview/Rendered toggle,
// and unsaved edits when leaving ClipEditor.
import { act, cleanup, fireEvent, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  atMinutesAgo,
  deferred,
  dialog,
  fakeRenderSha256,
  goTab,
  installUxBBridge,
  makeBaseDesk,
  makeDefaultEditState,
  makeEditContext,
  open,
  settle,
  text,
  withAccounts
} from './ux-b-kit'
import type { JobResults, JobSummary } from '../src/types'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function makeJob(overrides: Partial<JobSummary> = {}): JobSummary {
  return {
    id: '20261228_101500_job99',
    title: 'Founder Interview Episode',
    ingested: true,
    rendered: true,
    source: '/tmp/made-up/interview.mp4',
    status: 'done',
    started_at: atMinutesAgo(30),
    ...overrides
  }
}

function makeResults(jobId = '20261228_101500_job99', title = 'Founder Interview Episode'): JobResults {
  return {
    job_id: jobId,
    dir: `/tmp/made-up/${jobId}`,
    ingest: {
      title,
      media_path: '/tmp/made-up/interview.mp4',
      heatmap: null,
      probe: { duration_sec: 360, width: 1920, height: 1080 }
    },
    score: {
      clips: [
        {
          start: 10,
          end: 35,
          score: 8.8,
          best_platform: 'youtube',
          platform_scores: { youtube: 8.8, instagram: 8.3, tiktok: 8.5 },
          subscores: {},
          adjustments: [],
          signals_fired: ['hook'],
          signals_missing: [],
          confidence: 'high',
          summary: 'Opening founder story',
          arousal_pct: 82,
          heatmap_pct: null,
          curve_score: 8.4,
          music: null
        }
      ],
      llm_mode: 'publik',
      model: 'made-up-model',
      scored_count: 1
    },
    render: {
      outputs: [
        {
          clip: 0,
          path: '/tmp/made-up/clips/clip_01.mp4',
          score: 8.8,
          best_platform: 'youtube',
          duration: 25,
          words: 55,
          event_tags: 1
        }
      ],
      emoji_ok: true,
      caption_preset: 'classic'
    },
    events: null,
    candidates: null
  }
}

async function openStudio(opts: {
  jobs?: JobSummary[]
  jobResults?: Record<string, JobResults>
  editContexts?: Record<string, ReturnType<typeof makeEditContext>>
  accounts?: any[]
  captions?: Record<string, any>
  prepare?: (fake: any, kit: ReturnType<typeof installUxBBridge>) => void
} = {}) {
  const accounts = opts.accounts ?? [
    { id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }
  ]
  const run = await open({}, fake => {
    if (accounts.length > 0) {
      withAccounts(accounts)(fake)
      fake.state.desk = makeBaseDesk()
    } else {
      fake.state.accounts = []
      fake.state.desk = null
    }
    const kit = installUxBBridge(fake, {
      jobs: opts.jobs ?? [],
      jobResults: opts.jobResults ?? {},
      editContexts: opts.editContexts ?? {},
      captions: opts.captions
    })
    opts.prepare?.(fake, kit)
  })
  await goTab(run.user, 'Studio')
  await settle(60)
  return run
}

async function openClipEditorFromStudio(opts: {
  accounts?: any[]
  captions?: Record<string, any>
  prepare?: (fake: any, kit: ReturnType<typeof installUxBBridge>) => void
} = {}) {
  const job = makeJob()
  const results = makeResults(job.id)
  const ctx = makeEditContext({
    edit: makeDefaultEditState({ start: 10, end: 35, caption_preset: 'classic' })
  })
  const run = await openStudio({
    jobs: [job],
    jobResults: { [job.id]: results },
    editContexts: { [`${job.id}:0`]: ctx, [`${job.id}:1`]: ctx, [job.id]: ctx },
    accounts: opts.accounts,
    captions: opts.captions,
    prepare: opts.prepare
  })

  // Clicking a rendered past job opens ClipEditor directly in 1 click
  const jobBtn = screen.getByRole('button', { name: /^Founder Interview Episode/i })
  await run.user.click(jobBtn)
  await settle(80)
  return { ...run, job }
}

describe('UX61 Studio remembered choices and unified AI names', () => {
  it('remembers chosen style (Plain/Auto) and caption preset in localStorage across reopen and shows unified AI engine names', async () => {
    localStorage.clear()
    const run1 = await openStudio()

    // Unified AI names visible in Studio
    const body = text()
    expect(body).toMatch(/Publik API|Claude Code|Gemini key|Local Ollama/)

    // Switch style to Plain and choose a named caption preset
    const plainBtn = screen.queryByRole('button', { name: /^Plain$/i })
    if (plainBtn) {
      await run1.user.click(plainBtn)
      await settle(30)
    }

    const selects = [...document.querySelectorAll('select')]
    const presetSelect = selects.find(s =>
      [...s.options].some(o => /auto \(default\)/i.test(o.textContent ?? '') || /classic|bold/i.test(o.value))
    )
    expect(presetSelect).toBeTruthy()
    const namedOpt = [...presetSelect!.options].find(o => o.value && o.value !== 'auto' && o.value !== '')
    expect(namedOpt).toBeTruthy()
    await run1.user.selectOptions(presetSelect!, namedOpt!.value)
    await settle(40)

    // Unmount and re-open the app from scratch keeping localStorage
    const savedKeys = Object.keys(localStorage)
    expect(savedKeys.length).toBeGreaterThan(0)
    const snapshot: Record<string, string> = {}
    for (const k of savedKeys) snapshot[k] = localStorage.getItem(k)!
    cleanup()

    await openStudio({
      prepare: () => {
        for (const [k, v] of Object.entries(snapshot)) localStorage.setItem(k, v)
      }
    })

    // Verify restored style and caption preset
    if (plainBtn) {
      const restoredPlain = screen.getByRole('button', { name: /^Plain$/i })
      expect(
        restoredPlain.getAttribute('aria-pressed') === 'true' ||
          restoredPlain.className.includes('on') ||
          restoredPlain.className.includes('active')
      ).toBe(true)
    }
    const restoredSelect = [...document.querySelectorAll('select')].find(s =>
      [...s.options].some(o => o.value === namedOpt!.value)
    )
    expect(restoredSelect?.value).toBe(namedOpt!.value)
  })
})

describe('UX62, R3, R6, R7 Steps metadata, job title fallback, unreadable video, and dark-only app', () => {
  it('R3 shows file or title for a past job, never its job id number, and "Untitled video" when both are missing; R7 has no light theme toggle', async () => {
    const jobs: JobSummary[] = [
      makeJob({ id: '99887766', title: 'Named Session', source: '/tmp/a.mp4' }),
      makeJob({ id: '55443322', title: null, source: '/tmp/my-raw-file.mp4' }),
      makeJob({ id: '11223344', title: null, source: null })
    ]
    await openStudio({ jobs })

    const body = text()
    expect(body).toContain('Named Session')
    expect(body).toContain('my-raw-file.mp4')
    expect(body).toContain('Untitled video')
    expect(body).not.toContain('99887766')
    expect(body).not.toContain('55443322')
    expect(body).not.toContain('11223344')

    // R7: app is dark only (no Light mode / Theme toggle button anywhere)
    expect(screen.queryByRole('button', { name: /light mode|light theme|switch theme/i })).toBeNull()
  })

  it('UX62 shows clean Steps metadata without ". ·" or ".." double-period artifacts while a run is active', async () => {
    let emit!: (ev: string, payload: unknown) => Promise<void>
    const { user } = await openStudio({
      prepare: (fake, kit) => {
        emit = kit.emitTauriEvent
        fake.answers['run_job'] = () => null
      }
    })

    const urlInput = screen.getByPlaceholderText(/youtube|video|url|link|paste/i)
    await user.type(urlInput, 'https://youtube.com/watch?v=dQw4w9WgXcQ')
    const startBtn = screen.getByRole('button', { name: /make clips|start|run/i })
    await user.click(startBtn)
    await settle(60)

    await emit('pipeline-event', {
      event: 'stage_start',
      stage: 'ingest',
      duration_sec: 360
    })
    await emit('pipeline-event', {
      event: 'stage_done',
      stage: 'ingest',
      title: 'Clean Metadata Test Video',
      duration_sec: 360
    })
    await settle(50)

    const body = text()
    expect(body).toMatch(/Est\.\s+[^·]+\s*·\s*~\$/)
    expect(body).not.toMatch(/\.\s*·/)
    expect(body).not.toMatch(/(?<!\.)\.\.(?!\.)/)
  })

  it('R6 shows "This video file cannot be read." and one main "Choose another file" button when ingest fails on an unreadable video', async () => {
    const { user } = await openStudio({
      prepare: fake => {
        fake.answers['run_job'] = () =>
          Promise.reject('ingest: Invalid data found when processing input (moov atom not found)')
      }
    })

    const urlInput = screen.getByPlaceholderText(/youtube|video|url|link|paste/i)
    await user.type(urlInput, '/tmp/broken-video.mp4')
    await user.click(screen.getByRole('button', { name: /make clips|start|run/i }))
    await settle(80)

    const body = text()
    expect(body).toContain('This video file cannot be read.')
    expect(screen.getByRole('button', { name: /^Choose another file$/i })).toBeTruthy()
  })
})

describe('UX63 No duplicate Meta API button in Review top bar', () => {
  it('Review top bar does not render an IG or Meta API button (both with rendered clips and empty Review view)', async () => {
    const jobWithClips = makeJob({ id: 'job_with_clips', title: 'Founder Interview Episode' })
    const jobEmptyReview = makeJob({ id: 'job_empty_rev', title: 'No Clips Yet Session', rendered: true })
    const emptyRes: JobResults = {
      ...makeResults('job_empty_rev', 'No Clips Yet Session'),
      score: { clips: [], llm_mode: 'publik', model: 'made-up-model', scored_count: 0 }
    }
    const { user } = await openStudio({
      jobs: [jobWithClips, jobEmptyReview],
      jobResults: {
        [jobWithClips.id]: makeResults(jobWithClips.id),
        [jobEmptyReview.id]: emptyRes
      }
    })

    // Open the empty Review screen (renders Review's own top bar with "← Studio")
    await user.click(screen.getByRole('button', { name: /^No Clips Yet Session/i }))
    await settle(80)
    expect(screen.getByRole('button', { name: /← Studio/i })).toBeTruthy()
    expect(screen.queryByRole('button', { name: /^IG$|Meta API|Connect Instagram/i })).toBeNull()

    // Return to Studio and open the rendered clip view too
    await user.click(screen.getByRole('button', { name: /Studio/i }))
    await settle(50)
    await user.click(screen.getByRole('button', { name: /^Founder Interview Episode/i }))
    await settle(70)
    expect(screen.queryByRole('button', { name: /^IG$|Meta API|Connect Instagram/i })).toBeNull()
  })
})

describe('UX64 ClipEditor Send to bot, Post tab (caption-get/set, post-now), double-click and refusal handling', () => {
  it('offers 1-click Send to <account> beside Export for a local clip, switches to Post tab with caption-get/set & post-now, blocks double-send, and shows exact bot refusal', async () => {
    const queueGate = deferred<any>()
    const postGate = deferred<any>()

    const { fake, user, job } = await openClipEditorFromStudio({
      prepare: f => {
        const origQueue = f.answers['clip-queue']
        f.answers['clip-queue'] = (fl: Record<string, string>) => queueGate.promise.then(() => origQueue(fl))
        f.answers['post-now'] = () => postGate.promise
      }
    })

    // Beside Export (Save to Downloads), local rendered clip shows 1-click Send to Made Up Channel
    expect(screen.getByRole('button', { name: /export|save to downloads/i })).toBeTruthy()
    const sendBtn = screen.getByRole('button', { name: /send to made up channel/i })
    expect(sendBtn).toBeTruthy()

    // Rapid double-click on Send to <account> disables button while in flight and calls clip-queue ONLY ONCE
    await user.click(sendBtn)
    expect((sendBtn as HTMLButtonElement).disabled).toBe(true)
    await user.click(sendBtn)
    await settle(20)
    expect(fake.of('clip-queue')).toHaveLength(1)
    expect(fake.flags(fake.of('clip-queue')[0].args)).toMatchObject({
      file: '/tmp/made-up/clips/clip_01.mp4',
      account: 'acc1'
    })

    await act(async () => {
      queueGate.resolve(true)
    })
    await settle(70)

    // Now the clip has a bot clip_id -> Post tab is exposed
    const postTab = screen.getByRole('tab', { name: /^Post$/i })
    await user.click(postTab)
    await settle(60)

    expect(fake.of('caption-get').length).toBeGreaterThanOrEqual(1)
    expect(text()).toContain('#ad')

    // Save caption edits via caption-set
    const titleInput = screen.getByLabelText(/title/i) as HTMLInputElement
    await user.clear(titleInput)
    await user.type(titleInput, 'Edited From ClipEditor')
    await user.click(screen.getByRole('button', { name: /save caption/i }))
    await settle(50)
    expect(fake.of('caption-set').length).toBeGreaterThanOrEqual(1)
    expect(fake.flags(fake.of('caption-set').at(-1).args).title).toBe('Edited From ClipEditor')

    // Post now: double-click sends only once with exact --render-sha256; refusal shown verbatim
    const postNowBtn = screen.getByRole('button', { name: /post now/i })
    await user.click(postNowBtn)
    await user.click(postNowBtn)
    await settle(20)
    const expectedSha = fakeRenderSha256('/tmp/made-up/clips/clip_01.mp4', 'hash-v1')
    expect(
      fake.other.some(
        (c: any) =>
          c.cmd === 'edit_tool' &&
          JSON.stringify(c.args?.args) === JSON.stringify(['context', job.id, '0', '--render-sha256'])
      )
    ).toBe(true)
    expect(fake.of('post-now')).toHaveLength(1)
    expect(fake.flags(fake.of('post-now')[0].args)).toMatchObject({
      account: 'acc1',
      'render-sha256': expectedSha
    })

    await act(async () => {
      postGate.resolve({ ok: false, code: 'quiet_hours', error: 'Outside posting hours for Made Up Channel.' })
    })
    await settle(50)
    expect(text()).toContain('Not posted: Outside posting hours for Made Up Channel.')
    expect(screen.getByRole('button', { name: /^retry$/i })).toBeTruthy()
  })


  it('safely ignores a late clip-queue answer arriving after leaving ClipEditor', async () => {
    const gate = deferred<any>()
    const { fake, user } = await openClipEditorFromStudio({
      prepare: f => {
        f.answers['clip-queue'] = () => gate.promise
      }
    })
    await user.click(screen.getByRole('button', { name: /send to made up channel/i }))
    await settle(20)
    expect(fake.of('clip-queue')).toHaveLength(1)

    await user.click(screen.getByRole('button', { name: /← Back/i }))
    await settle(40)

    await act(async () => {
      gate.resolve({ ok: false, code: 'refused', error: 'Late editor queue refusal.' })
    })
    await settle(40)
    expect(dialog()).toBeNull()
  })

  it('hides Send to <account> when no account is connected', async () => {
    await openClipEditorFromStudio({ accounts: [] })
    expect(screen.queryByRole('button', { name: /send to /i })).toBeNull()
  })
})

describe('UX65 ClipEditor keyboard shortcuts, text-field suppression, Preview/Rendered toggle, and unsaved edits on leave', () => {
  it('supports Space, ArrowLeft/Right (1s and 5s with Shift), Undo/Redo, Cmd/Ctrl+S, Preview/Rendered labels, and NEVER fires shortcuts while typing in a text field', async () => {
    const { fake, user } = await openClipEditorFromStudio()

    // Video mode toggle labeled Preview / Rendered
    expect(screen.getByRole('button', { name: /^Preview$/i })).toBeTruthy()
    expect(screen.getByRole('button', { name: /^Rendered$/i })).toBeTruthy()

    const video = document.querySelector('video') as HTMLVideoElement | null
    expect(video).toBeTruthy()
    const playSpy = vi.spyOn(video!, 'play').mockImplementation(async () => {})
    const pauseSpy = vi.spyOn(video!, 'pause').mockImplementation(() => {})
    Object.defineProperty(video!, 'paused', { value: true, configurable: true, writable: true })
    Object.defineProperty(video!, 'currentTime', { value: 15, configurable: true, writable: true })

    // Space outside input toggles play
    fireEvent.keyDown(window, { key: ' ', code: 'Space' })
    await settle(20)
    expect(playSpy).toHaveBeenCalledTimes(1)

    // ArrowRight seeks +1s, Shift+ArrowRight seeks +5s, ArrowLeft seeks -1s
    fireEvent.keyDown(window, { key: 'ArrowRight' })
    expect(video!.currentTime).toBe(16)
    fireEvent.keyDown(window, { key: 'ArrowRight', shiftKey: true })
    expect(video!.currentTime).toBe(21)
    fireEvent.keyDown(window, { key: 'ArrowLeft' })
    expect(video!.currentTime).toBe(20)
    fireEvent.keyDown(window, { key: 'ArrowLeft', shiftKey: true })
    expect(video!.currentTime).toBe(15)

    // Open the Headline tab to focus a text field and verify shortcuts DO NOT fire while typing
    const headlineTab = screen.getByRole('tab', { name: /^Headline$/i })
    await user.click(headlineTab)
    await settle(40)
    const textField = document.querySelector<HTMLInputElement | HTMLTextAreaElement>(
      'input[type="text"], input:not([type]), textarea'
    )
    expect(textField).toBeTruthy()
    textField!.focus()

    const playCallsBefore = playSpy.mock.calls.length
    const pauseCallsBefore = pauseSpy.mock.calls.length
    const timeBefore = video!.currentTime
    const renderCallsBefore = fake.other.filter((c: any) => c.cmd === 'run_edit_render').length

    // Typing Space and ArrowRight inside a text input MUST NOT play/pause or seek the video
    fireEvent.keyDown(textField!, { key: ' ', code: 'Space' })
    fireEvent.keyDown(textField!, { key: 'ArrowRight' })
    fireEvent.keyDown(textField!, { key: 'ArrowLeft', shiftKey: true })
    await settle(20)

    expect(playSpy.mock.calls.length).toBe(playCallsBefore)
    expect(pauseSpy.mock.calls.length).toBe(pauseCallsBefore)
    expect(video!.currentTime).toBe(timeBefore)

    // Blur text field and test Cmd/Ctrl+S triggers render
    textField!.blur()
    fireEvent.keyDown(window, { key: 's', ctrlKey: true })
    await settle(50)
    expect(fake.other.filter((c: any) => c.cmd === 'run_edit_render').length).toBeGreaterThan(renderCallsBefore)

    // Test Undo (Ctrl+Z) and Redo (Ctrl+Y) after an edit
    await user.type(textField!, 'Draft Headline')
    await settle(30)
    const editedVal = textField!.value
    textField!.blur()

    fireEvent.keyDown(window, { key: 'z', ctrlKey: true })
    await settle(30)
    expect(textField!.value).not.toBe(editedVal)

    fireEvent.keyDown(window, { key: 'y', ctrlKey: true })
    await settle(30)
    expect(textField!.value).toBe(editedVal)

    // Also test Cmd/Ctrl+Shift+Z redo
    fireEvent.keyDown(window, { key: 'z', ctrlKey: true })
    await settle(30)
    expect(textField!.value).not.toBe(editedVal)
    fireEvent.keyDown(window, { key: 'z', ctrlKey: true, shiftKey: true })
    await settle(30)
    expect(textField!.value).toBe(editedVal)
  })

  it('guards or saves unsaved edits when leaving ClipEditor so edits are not silently lost', async () => {
    const { fake, user } = await openClipEditorFromStudio()

    const headlineTab = screen.getByRole('tab', { name: /^Headline$/i })
    await user.click(headlineTab)
    await settle(40)
    const textField = document.querySelector<HTMLInputElement | HTMLTextAreaElement>(
      'input[type="text"], input:not([type]), textarea'
    )
    expect(textField).toBeTruthy()
    await user.type(textField!, 'Unsaved change before leaving')
    await settle(30)

    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const backBtn = screen.getByRole('button', { name: /← Back/i })
    await user.click(backBtn)
    await settle(60)

    const stayedInEditor = Boolean(document.querySelector('video'))
    const warned = confirmSpy.mock.calls.length > 0 || Boolean(dialog())
    const savedOnExit = fake.other.some((c: any) => c.cmd === 'save_clip_edits')
    expect(warned || stayedInEditor || savedOnExit).toBe(true)
  })
})
