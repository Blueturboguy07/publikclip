// @vitest-environment jsdom
// UX71: What is on screen is what is posted.
// Tested in BOTH the Clips detail sheet and ClipEditor's Post tab:
// unsaved title only, caption only, both, none; refused save (nothing posted, reason shown);
// save answer changes text; slow save + double-click on Post now (1 caption-set then 1 post-now);
// over a limit; after a successful post; switching to another clip (2nd/3rd) while a save or post
// is in flight (late answer must not touch the other clip); Reset to auto after typing.
import { act, cleanup, fireEvent, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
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
import type { RawStored } from '../src/desk/types'
import { openDetails } from './cards'

afterEach(cleanup)

/** View details of the card, then "Open in editor", as a person gets to the Post tab. */
async function openInEditor(user: any, title: string) {
  const d = await openDetails(user, title)
  await user.click(within(d).getByRole('button', { name: /^Open in editor$/i }))
}

function makeThreeClipJob(): { job: JobSummary; results: JobResults } {
  const jobId = 'job_ux71_multi'
  const job: JobSummary = {
    id: jobId,
    title: 'Multi Clip Session',
    ingested: true,
    rendered: true,
    source: '/tmp/made-up/multi.mp4',
    status: 'done',
    started_at: atMinutesAgo(25)
  }
  const makeClip = (idx: number, summary: string) => ({
    start: 10 + idx * 30,
    end: 35 + idx * 30,
    score: 8.5 - idx * 0.2,
    best_platform: 'youtube',
    platform_scores: { youtube: 8.5, instagram: 8.1, tiktok: 8.2 },
    subscores: {},
    adjustments: [],
    signals_fired: ['hook'],
    signals_missing: [],
    confidence: 'high',
    summary,
    arousal_pct: 80,
    heatmap_pct: null,
    curve_score: 8.0,
    music: null
  })
  const results: JobResults = {
    job_id: jobId,
    dir: `/tmp/made-up/${jobId}`,
    ingest: {
      title: 'Multi Clip Session',
      media_path: '/tmp/made-up/multi.mp4',
      heatmap: null,
      probe: { duration_sec: 360, width: 1920, height: 1080 }
    },
    score: {
      clips: [
        makeClip(0, 'First Editor Clip'),
        makeClip(1, 'Second Editor Clip'),
        makeClip(2, 'Third Editor Clip')
      ],
      llm_mode: 'publik',
      model: 'made-up-model',
      scored_count: 3
    },
    render: {
      outputs: [0, 1, 2].map(i => ({
        clip: i,
        path: `/tmp/made-up/clips/multi_0${i + 1}.mp4`,
        score: 8.5 - i * 0.2,
        best_platform: 'youtube',
        duration: 25,
        words: 55,
        event_tags: 1
      })),
      emoji_ok: true,
      caption_preset: 'classic'
    },
    events: null,
    candidates: null
  }
  return { job, results }
}

async function openClipsForUx71(opts: {
  stored?: RawStored[]
  captions?: Record<string, any>
  prepare?: (fake: any, kit: ReturnType<typeof installUxBBridge>) => void
} = {}) {
  const stored: RawStored[] = opts.stored ?? [
    { clip_id: 'c_one', title: 'Item One', account: 'acc1', platform: 'youtube', state: 'ready', editable: true, job_id: 'job_ux71_multi', clip_index: 0 },
    { clip_id: 'c_two', title: 'Item Two', account: 'acc1', platform: 'youtube', state: 'ready', editable: true, job_id: 'job_ux71_multi', clip_index: 1 },
    { clip_id: 'c_three', title: 'Item Three', account: 'acc1', platform: 'youtube', state: 'ready', editable: true, job_id: 'job_ux71_multi', clip_index: 2 }
  ]
  const captions = opts.captions ?? {
    c_one: {
      clip_id: 'c_one',
      platform: 'youtube',
      title: 'Start Title One',
      caption: 'Start Caption One',
      title_limit: 30,
      caption_limit: 50,
      caption_limits: { youtube: 50, instagram: 50, tiktok: 50 },
      ad_label: '#ad',
      problems: []
    },
    c_two: {
      clip_id: 'c_two',
      platform: 'youtube',
      title: 'Start Title Two',
      caption: 'Start Caption Two',
      title_limit: 30,
      caption_limit: 50,
      caption_limits: { youtube: 50, instagram: 50, tiktok: 50 },
      ad_label: '#ad',
      problems: []
    },
    c_three: {
      clip_id: 'c_three',
      platform: 'youtube',
      title: 'Start Title Three',
      caption: 'Start Caption Three',
      title_limit: 30,
      caption_limit: 50,
      caption_limits: { youtube: 50, instagram: 50, tiktok: 50 },
      ad_label: '#ad',
      problems: []
    }
  }
  const { job, results } = makeThreeClipJob()
  const ctx0 = makeEditContext({
    edit: makeDefaultEditState(),
    rendered_path: '/tmp/made-up/clips/multi_01.mp4',
    rendered_edit_hash: 'hash-c1'
  })
  const ctx1 = makeEditContext({
    edit: makeDefaultEditState(),
    rendered_path: '/tmp/made-up/clips/multi_02.mp4',
    rendered_edit_hash: 'hash-c2'
  })
  const ctx2 = makeEditContext({
    edit: makeDefaultEditState(),
    rendered_path: '/tmp/made-up/clips/multi_03.mp4',
    rendered_edit_hash: 'hash-c3'
  })

  const run = await open({}, fake => {
    withAccounts([
      { id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }
    ])(fake)
    fake.state.desk = makeBaseDesk({ stored_clips: stored })
    const kit = installUxBBridge(fake, {
      jobs: [job],
      jobResults: { [job.id]: results },
      editContexts: {
        [`${job.id}:0`]: ctx0,
        [`${job.id}:1`]: ctx1,
        [`${job.id}:2`]: ctx2,
        [job.id]: ctx0
      },
      captions
    })
    const idxByClip: Record<string, number> = { c_one: 0, c_two: 1, c_three: 2 }
    fake.answers['clip-job'] = (fl: Record<string, string>) => {
      const idx = idxByClip[fl.id] ?? 0
      return {
        ok: true,
        job_id: job.id,
        clip_index: idx,
        path: `/tmp/made-up/clips/multi_0${idx + 1}.mp4`
      }
    }
    opts.prepare?.(fake, kit)
  })
  await goTab(run.user, 'Clips')
  await settle(60)
  return run
}

async function openSheetFor(user: any, rowTitle: string) {
  await openDetails(user, rowTitle)
  await settle(60)
  const d = dialog()!
  expect(d).toBeTruthy()
  return d
}

function panelControls(container: HTMLElement) {
  const titleInput = within(container).getByLabelText(/title/i) as HTMLInputElement
  const captionInput = within(container).getByPlaceholderText(/post caption/i) as HTMLTextAreaElement
  const postNowBtn = within(container).getByRole('button', { name: /post now/i }) as HTMLButtonElement
  const saveBtn = within(container).getByRole('button', { name: /save caption/i }) as HTMLButtonElement
  const resetBtn = within(container).getByRole('button', { name: /reset to auto/i }) as HTMLButtonElement
  return { titleInput, captionInput, postNowBtn, saveBtn, resetBtn }
}

async function openEditorPostTab(opts: {
  captions?: Record<string, any>
  clipRowTitle?: string
  prepare?: (fake: any, kit: ReturnType<typeof installUxBBridge>) => void
} = {}) {
  const run = await openClipsForUx71({ captions: opts.captions, prepare: opts.prepare })
  await openInEditor(run.user, opts.clipRowTitle ?? 'Item One')
  await settle(80)
  const postTab = screen.getByRole('tab', { name: /^Post$/i })
  await run.user.click(postTab)
  await settle(70)
  const panel = screen.getByRole('region', { name: /post caption and publishing/i })
  return { ...run, panel }
}

const SHA_ONE = fakeRenderSha256('/tmp/made-up/clips/multi_01.mp4', 'hash-c1')
const SHA_TWO = fakeRenderSha256('/tmp/made-up/clips/multi_02.mp4', 'hash-c2')
const SHA_THREE = fakeRenderSha256('/tmp/made-up/clips/multi_03.mp4', 'hash-c3')

describe('UX71 in Clips detail sheet: what is on screen is what is posted', () => {
  it('saves unsaved title only before calling post-now once, and shows "Your new text is saved first"', async () => {
    const order: string[] = []
    const { fake, user } = await openClipsForUx71({
      prepare: f => {
        const origSet = f.answers['caption-set']
        const origEdit = f.answers['edit_tool']
        const origPost = f.answers['post-now']
        f.answers['caption-set'] = (fl: Record<string, string>) => {
          order.push('caption-set')
          return origSet(fl)
        }
        f.answers['edit_tool'] = (args: { args?: string[] }) => {
          if (args?.args?.includes('--render-sha256')) order.push('edit-context-sha')
          return origEdit(args)
        }
        f.answers['post-now'] = (fl: Record<string, string>) => {
          order.push('post-now')
          return origPost(fl)
        }
      }
    })

    const d = await openSheetFor(user, 'Item One')
    const { titleInput, postNowBtn } = panelControls(d)
    expect(text(d)).not.toContain('Your new text is saved first')

    await user.clear(titleInput)
    await user.type(titleInput, 'Fresh Title Only')
    await settle(20)
    expect(text(d)).toContain('Your new text is saved first')

    await user.click(postNowBtn)
    await settle(60)

    expect(order).toEqual(['caption-set', 'edit-context-sha', 'post-now'])
    expect(fake.of('caption-set')).toHaveLength(1)
    expect(fake.flags(fake.of('caption-set')[0].args)).toMatchObject({
      id: 'c_one',
      title: 'Fresh Title Only',
      caption: 'Start Caption One'
    })
    expect(fake.of('post-now')).toHaveLength(1)
    expect(fake.flags(fake.of('post-now')[0].args)).toEqual({
      clip: 'c_one',
      account: 'acc1',
      'render-sha256': SHA_ONE
    })
    expect(text(d)).toContain('Posted')
    // After a successful post of this clip, Post now is disabled
    expect(postNowBtn.disabled).toBe(true)
  })

  it('saves unsaved caption only, both unsaved, and skips caption-set when nothing is unsaved', async () => {
    const { fake, user } = await openClipsForUx71()

    // 1. Caption only on Item One
    let d = await openSheetFor(user, 'Item One')
    let ctrl = panelControls(d)
    await user.clear(ctrl.captionInput)
    await user.type(ctrl.captionInput, 'Fresh Caption Only')
    await settle(20)
    expect(text(d)).toContain('Your new text is saved first')
    await user.click(ctrl.postNowBtn)
    await settle(60)
    expect(fake.of('caption-set')).toHaveLength(1)
    expect(fake.flags(fake.of('caption-set')[0].args)).toMatchObject({
      id: 'c_one',
      title: 'Start Title One',
      caption: 'Fresh Caption Only'
    })
    expect(fake.of('post-now')).toHaveLength(1)
    expect(fake.flags(fake.of('post-now')[0].args)).toEqual({
      clip: 'c_one',
      account: 'acc1',
      'render-sha256': SHA_ONE
    })
    await user.keyboard('{Escape}')
    await settle(30)

    // 2. Both title and caption unsaved on Item Two (2nd item)
    d = await openSheetFor(user, 'Item Two')
    ctrl = panelControls(d)
    await user.clear(ctrl.titleInput)
    await user.type(ctrl.titleInput, 'Both New Title')
    await user.clear(ctrl.captionInput)
    await user.type(ctrl.captionInput, 'Both New Caption')
    await settle(20)
    expect(text(d)).toContain('Your new text is saved first')
    await user.click(ctrl.postNowBtn)
    await settle(60)
    expect(fake.of('caption-set')).toHaveLength(2)
    expect(fake.flags(fake.of('caption-set')[1].args)).toMatchObject({
      id: 'c_two',
      title: 'Both New Title',
      caption: 'Both New Caption'
    })
    expect(fake.of('post-now')).toHaveLength(2)
    expect(fake.flags(fake.of('post-now')[1].args)).toEqual({
      clip: 'c_two',
      account: 'acc1',
      'render-sha256': SHA_TWO
    })
    await user.keyboard('{Escape}')
    await settle(30)

    // 3. None unsaved on Item Three (3rd item) -> no caption-set before post-now
    d = await openSheetFor(user, 'Item Three')
    ctrl = panelControls(d)
    expect(text(d)).not.toContain('Your new text is saved first')
    await user.click(ctrl.postNowBtn)
    await settle(60)
    expect(fake.of('caption-set')).toHaveLength(2)
    expect(fake.of('post-now')).toHaveLength(3)
    expect(fake.flags(fake.of('post-now')[2].args)).toEqual({
      clip: 'c_three',
      account: 'acc1',
      'render-sha256': SHA_THREE
    })
  })

  it('when bot refuses the save: posts nothing, shows the bot reason, and keeps Post now usable', async () => {
    const { fake, user } = await openClipsForUx71({
      prepare: f => {
        f.answers['caption-set'] = () => ({
          ok: false,
          code: 'banned_word',
          error: 'Caption includes a blocked sponsor link.'
        })
      }
    })

    const d = await openSheetFor(user, 'Item Two')
    const { captionInput, postNowBtn } = panelControls(d)
    await user.clear(captionInput)
    await user.type(captionInput, 'Bad link caption')
    await user.click(postNowBtn)
    await settle(60)

    expect(fake.of('caption-set')).toHaveLength(1)
    expect(
      fake.other.filter((c: any) => c.cmd === 'edit_tool' && c.args?.args?.includes('--render-sha256'))
    ).toHaveLength(0)
    expect(fake.of('post-now')).toHaveLength(0)
    expect(text(d)).toContain('Caption includes a blocked sponsor link.')
    expect(postNowBtn.disabled).toBe(false)
  })

  it('updates on-screen inputs when the bot save answer changes the text, and disables Post now when over a limit', async () => {
    const { fake, user } = await openClipsForUx71({
      prepare: f => {
        const orig = f.answers['caption-set']
        f.answers['caption-set'] = (fl: Record<string, string>) => {
          const base = orig(fl)
          return {
            ...base,
            title: 'Cleaned By Bot',
            caption: 'Cleaned Caption By Bot'
          }
        }
      }
    })

    const d = await openSheetFor(user, 'Item One')
    const { titleInput, captionInput, postNowBtn } = panelControls(d)

    // Over title limit (30) -> Post now disabled
    await user.clear(titleInput)
    await user.type(titleInput, 'T'.repeat(31))
    await settle(20)
    expect(postNowBtn.disabled).toBe(true)

    // Back within title limit, over caption limit (50) -> Post now still disabled
    await user.clear(titleInput)
    await user.type(titleInput, 'Within Limit')
    await user.clear(captionInput)
    await user.type(captionInput, 'C'.repeat(51))
    await settle(20)
    expect(postNowBtn.disabled).toBe(true)

    // Both within limits -> Post now enabled, save answer changes text on screen, then posts once
    await user.clear(captionInput)
    await user.type(captionInput, 'Raw caption text')
    await settle(20)
    expect(postNowBtn.disabled).toBe(false)

    await user.click(postNowBtn)
    await settle(60)

    expect(titleInput.value).toBe('Cleaned By Bot')
    expect(captionInput.value).toBe('Cleaned Caption By Bot')
    expect(fake.of('post-now')).toHaveLength(1)
    expect(fake.flags(fake.of('post-now')[0].args)).toEqual({
      clip: 'c_one',
      account: 'acc1',
      'render-sha256': SHA_ONE
    })
    expect(text(d)).toContain('Posted')
    expect(postNowBtn.disabled).toBe(true)
  })

  it('slow save with double-click on Post now sends exactly one caption-set then one post-now in strict order', async () => {
    const saveGate = deferred<any>()
    const postGate = deferred<any>()
    const order: string[] = []

    const { fake, user } = await openClipsForUx71({
      prepare: f => {
        const origSet = f.answers['caption-set']
        const origPost = f.answers['post-now']
        f.answers['caption-set'] = (fl: Record<string, string>) => {
          order.push('caption-set:start')
          return saveGate.promise.then(() => {
            order.push('caption-set:done')
            return origSet(fl)
          })
        }
        f.answers['post-now'] = (fl: Record<string, string>) => {
          order.push('post-now:start')
          return postGate.promise.then(() => {
            order.push('post-now:done')
            return origPost(fl)
          })
        }
      }
    })

    const d = await openSheetFor(user, 'Item One')
    const { titleInput, postNowBtn } = panelControls(d)
    await user.clear(titleInput)
    await user.type(titleInput, 'Slow Save Title')
    await settle(20)

    // Double-click Post now while save is pending
    fireEvent.click(postNowBtn)
    fireEvent.click(postNowBtn)
    await settle(20)
    expect(postNowBtn.disabled).toBe(true)
    await user.click(postNowBtn)
    await settle(20)

    // Still only 1 caption-set, and 0 post-now before save resolves
    expect(fake.of('caption-set')).toHaveLength(1)
    expect(fake.of('post-now')).toHaveLength(0)

    await act(async () => {
      saveGate.resolve(true)
    })
    await settle(40)

    // Now post-now started once; button still disabled while posting
    expect(fake.of('caption-set')).toHaveLength(1)
    expect(fake.of('post-now')).toHaveLength(1)
    expect(postNowBtn.disabled).toBe(true)

    await act(async () => {
      postGate.resolve(true)
    })
    await settle(50)

    expect(order).toEqual(['caption-set:start', 'caption-set:done', 'post-now:start', 'post-now:done'])
    expect(fake.flags(fake.of('post-now')[0].args)).toEqual({
      clip: 'c_one',
      account: 'acc1',
      'render-sha256': SHA_ONE
    })
    expect(text(d)).toContain('Posted')
    expect(postNowBtn.disabled).toBe(true)
  })

  it('switching to the 2nd or 3rd clip while a save or a post is in flight never touches the other clip', async () => {
    const saveGate = deferred<any>()
    const postGate = deferred<any>()

    const { user } = await openClipsForUx71({
      prepare: f => {
        const origSet = f.answers['caption-set']
        const origPost = f.answers['post-now']
        f.answers['caption-set'] = (fl: Record<string, string>) => {
          if (fl.id === 'c_one') return saveGate.promise.then(() => ({ ...origSet(fl), title: 'LATE CLIP 1 TITLE', caption: 'LATE CLIP 1 CAPTION' }))
          return origSet(fl)
        }
        f.answers['post-now'] = (fl: Record<string, string>) => {
          if (fl.clip === 'c_two') return postGate.promise.then(() => origPost(fl))
          return origPost(fl)
        }
      }
    })

    // Start slow save+post on Clip 1, then switch to Clip 2 (2nd item)
    let d = await openSheetFor(user, 'Item One')
    let ctrl = panelControls(d)
    await user.clear(ctrl.titleInput)
    await user.type(ctrl.titleInput, 'In Flight Clip 1')
    await user.click(ctrl.postNowBtn)
    await settle(20)

    await user.keyboard('{Escape}')
    await settle(30)

    d = await openSheetFor(user, 'Item Two')
    ctrl = panelControls(d)
    expect(ctrl.titleInput.value).toBe('Start Title Two')
    expect(ctrl.captionInput.value).toBe('Start Caption Two')

    // Late save answer for Clip 1 arrives while viewing Clip 2
    await act(async () => {
      saveGate.resolve(true)
    })
    await settle(60)

    // Clip 2 must remain completely untouched
    expect(ctrl.titleInput.value).toBe('Start Title Two')
    expect(ctrl.captionInput.value).toBe('Start Caption Two')
    expect(ctrl.postNowBtn.disabled).toBe(false)
    expect(text(d)).not.toContain('LATE CLIP 1')

    // Now start slow post-now on Clip 2, then switch to Clip 3 (3rd item)
    await user.click(ctrl.postNowBtn)
    await settle(20)
    await user.keyboard('{Escape}')
    await settle(30)

    d = await openSheetFor(user, 'Item Three')
    ctrl = panelControls(d)
    expect(ctrl.titleInput.value).toBe('Start Title Three')
    expect(ctrl.postNowBtn.disabled).toBe(false)

    // Late post-now success for Clip 2 arrives while viewing Clip 3
    await act(async () => {
      postGate.resolve(true)
    })
    await settle(60)

    // Clip 3 must NOT become disabled/posted or show Clip 2's post result
    expect(ctrl.titleInput.value).toBe('Start Title Three')
    expect(ctrl.postNowBtn.disabled).toBe(false)
    expect(text(d)).not.toContain('POSTED901')
  })

  it('Reset to auto after typing updates BOTH title and caption to follow the bot answer', async () => {
    const { fake, user } = await openClipsForUx71({
      prepare: f => {
        const orig = f.answers['caption-set']
        f.answers['caption-set'] = (fl: Record<string, string>) => {
          if (fl.clear) {
            return {
              ...orig(fl),
              title: 'Auto Generated Title',
              caption: 'Auto Generated Caption'
            }
          }
          return orig(fl)
        }
      }
    })

    const d = await openSheetFor(user, 'Item Two')
    const { titleInput, captionInput, resetBtn } = panelControls(d)

    await user.clear(titleInput)
    await user.type(titleInput, 'Typed Custom Title')
    await user.clear(captionInput)
    await user.type(captionInput, 'Typed Custom Caption')
    await settle(20)
    expect(text(d)).toContain('Your new text is saved first')

    await user.click(resetBtn)
    await settle(60)

    const clearCall = fake.of('caption-set').at(-1)
    expect(clearCall).toBeTruthy()
    expect(fake.flags(clearCall.args)).toMatchObject({ id: 'c_two', clear: true })
    expect(titleInput.value).toBe('Auto Generated Title')
    expect(captionInput.value).toBe('Auto Generated Caption')
    expect(text(d)).not.toContain('Your new text is saved first')
  })
})

describe('UX71 in ClipEditor Post tab: what is on screen is what is posted', () => {
  it('handles unsaved title only, caption only, both, none, over-limit, and disables Post now after successful post', async () => {
    const { fake, user, panel } = await openEditorPostTab({ clipRowTitle: 'Item One' })
    const { titleInput, captionInput, postNowBtn } = panelControls(panel)

    // Over limit disables Post now
    await user.clear(titleInput)
    await user.type(titleInput, 'Z'.repeat(31))
    await settle(20)
    expect(postNowBtn.disabled).toBe(true)

    // Unsaved title only -> "Your new text is saved first" -> saves then posts once
    await user.clear(titleInput)
    await user.type(titleInput, 'Editor Unsaved Title')
    await settle(20)
    expect(text(panel)).toContain('Your new text is saved first')
    expect(postNowBtn.disabled).toBe(false)

    await user.click(postNowBtn)
    await settle(60)

    expect(fake.of('caption-set')).toHaveLength(1)
    expect(fake.flags(fake.of('caption-set')[0].args)).toMatchObject({
      id: 'c_one',
      title: 'Editor Unsaved Title',
      caption: 'Start Caption One'
    })
    expect(fake.of('post-now')).toHaveLength(1)
    expect(fake.flags(fake.of('post-now')[0].args)).toEqual({
      clip: 'c_one',
      account: 'acc1',
      'render-sha256': SHA_ONE
    })
    expect(text(panel)).toContain('Posted')
    expect(postNowBtn.disabled).toBe(true)
  })

  it('in Post tab: saves caption only, both unsaved, and none unsaved cleanly across separate clips', async () => {
    // Caption only
    const r1 = await openEditorPostTab({ clipRowTitle: 'Item One' })
    let c = panelControls(r1.panel)
    await r1.user.clear(c.captionInput)
    await r1.user.type(c.captionInput, 'Editor Caption Only')
    await r1.user.click(c.postNowBtn)
    await settle(60)
    expect(r1.fake.of('caption-set')).toHaveLength(1)
    expect(r1.fake.flags(r1.fake.of('caption-set')[0].args)).toMatchObject({
      id: 'c_one',
      title: 'Start Title One',
      caption: 'Editor Caption Only'
    })
    expect(r1.fake.of('post-now')).toHaveLength(1)
    expect(r1.fake.flags(r1.fake.of('post-now')[0].args)).toEqual({
      clip: 'c_one',
      account: 'acc1',
      'render-sha256': SHA_ONE
    })
    cleanup()

    // Both unsaved on 2nd clip
    const r2 = await openEditorPostTab({ clipRowTitle: 'Item Two' })
    c = panelControls(r2.panel)
    await r2.user.clear(c.titleInput)
    await r2.user.type(c.titleInput, 'Editor Both Title')
    await r2.user.clear(c.captionInput)
    await r2.user.type(c.captionInput, 'Editor Both Caption')
    await r2.user.click(c.postNowBtn)
    await settle(60)
    expect(r2.fake.of('caption-set')).toHaveLength(1)
    expect(r2.fake.flags(r2.fake.of('caption-set')[0].args)).toMatchObject({
      id: 'c_two',
      title: 'Editor Both Title',
      caption: 'Editor Both Caption'
    })
    expect(r2.fake.of('post-now')).toHaveLength(1)
    expect(r2.fake.flags(r2.fake.of('post-now')[0].args)).toEqual({
      clip: 'c_two',
      account: 'acc1',
      'render-sha256': SHA_TWO
    })
    cleanup()

    // None unsaved on 3rd clip -> 0 caption-set, 1 post-now
    const r3 = await openEditorPostTab({ clipRowTitle: 'Item Three' })
    c = panelControls(r3.panel)
    expect(text(r3.panel)).not.toContain('Your new text is saved first')
    await r3.user.click(c.postNowBtn)
    await settle(60)
    expect(r3.fake.of('caption-set')).toHaveLength(0)
    expect(r3.fake.of('post-now')).toHaveLength(1)
    expect(r3.fake.flags(r3.fake.of('post-now')[0].args)).toEqual({
      clip: 'c_three',
      account: 'acc1',
      'render-sha256': SHA_THREE
    })
  })

  it('in Post tab: refused save posts nothing and shows reason; save answer changes text; slow save + double-click runs 1 caption-set then 1 post-now; Reset to auto updates both fields', async () => {
    // 1. Refused save
    const r1 = await openEditorPostTab({
      clipRowTitle: 'Item One',
      prepare: f => {
        f.answers['caption-set'] = () => ({ ok: false, code: 'refused', error: 'Editor save refused by bot.' })
      }
    })
    let c = panelControls(r1.panel)
    await r1.user.clear(c.titleInput)
    await r1.user.type(c.titleInput, 'Refused Title')
    await r1.user.click(c.postNowBtn)
    await settle(60)
    expect(r1.fake.of('post-now')).toHaveLength(0)
    expect(text(r1.panel)).toContain('Editor save refused by bot.')
    cleanup()

    // 2. Slow save + double-click + save answer changing text + Reset to auto
    const saveGate = deferred<any>()
    const order: string[] = []
    const r2 = await openEditorPostTab({
      clipRowTitle: 'Item Two',
      prepare: f => {
        const origSet = f.answers['caption-set']
        const origPost = f.answers['post-now']
        f.answers['caption-set'] = (fl: Record<string, string>) => {
          if (fl.clear) {
            return { ...origSet(fl), title: 'Editor Auto Title', caption: 'Editor Auto Caption' }
          }
          order.push('caption-set')
          return saveGate.promise.then(() => ({
            ...origSet(fl),
            title: 'Bot Rewritten Title',
            caption: 'Bot Rewritten Caption'
          }))
        }
        f.answers['post-now'] = (fl: Record<string, string>) => {
          order.push('post-now')
          return origPost(fl)
        }
      }
    })
    c = panelControls(r2.panel)

    // Reset to auto after typing
    await r2.user.clear(c.titleInput)
    await r2.user.type(c.titleInput, 'Temp Typed')
    await r2.user.clear(c.captionInput)
    await r2.user.type(c.captionInput, 'Temp Cap')
    await r2.user.click(c.resetBtn)
    await settle(60)
    expect(c.titleInput.value).toBe('Editor Auto Title')
    expect(c.captionInput.value).toBe('Editor Auto Caption')

    // Slow save + double click on Post now
    await r2.user.clear(c.titleInput)
    await r2.user.type(c.titleInput, 'Pending Title')
    fireEvent.click(c.postNowBtn)
    fireEvent.click(c.postNowBtn)
    await settle(20)
    expect(c.postNowBtn.disabled).toBe(true)
    expect(r2.fake.of('caption-set')).toHaveLength(2) // 1 reset + 1 save
    expect(r2.fake.of('post-now')).toHaveLength(0)

    await act(async () => {
      saveGate.resolve(true)
    })
    await settle(60)
    expect(order).toEqual(['caption-set', 'post-now'])
    expect(r2.fake.flags(r2.fake.of('post-now')[0].args)).toEqual({
      clip: 'c_two',
      account: 'acc1',
      'render-sha256': SHA_TWO
    })
    expect(c.titleInput.value).toBe('Bot Rewritten Title')
    expect(c.captionInput.value).toBe('Bot Rewritten Caption')
    expect(text(r2.panel)).toContain('Posted')
    expect(c.postNowBtn.disabled).toBe(true)
  })

  it('in Post tab: switching to Clip 2 while a save or post is in flight on Clip 1 does not touch Clip 2', async () => {
    const saveGate = deferred<any>()
    const { user, panel } = await openEditorPostTab({
      clipRowTitle: 'Item One',
      prepare: f => {
        const origSet = f.answers['caption-set']
        f.answers['caption-set'] = (fl: Record<string, string>) => {
          if (fl.id === 'c_one') {
            return saveGate.promise.then(() => ({
              ...origSet(fl),
              title: 'LATE EDITOR 1 TITLE',
              caption: 'LATE EDITOR 1 CAPTION'
            }))
          }
          return origSet(fl)
        }
      }
    })
    const c = panelControls(panel)
    await user.clear(c.titleInput)
    await user.type(c.titleInput, 'Clip 1 Pending')
    await user.click(c.postNowBtn)
    await settle(20)

    // Leave Clip 1 back to Clips and open Clip 2 in ClipEditor Post tab
    await user.click(screen.getByRole('button', { name: /← Back/i }))
    await settle(60)
    await openInEditor(user, 'Item Two')
    await settle(80)
    await user.click(screen.getByRole('tab', { name: /^Post$/i }))
    await settle(60)

    const panel2 = screen.getByRole('region', { name: /post caption and publishing/i })
    const c2 = panelControls(panel2)
    expect(c2.titleInput.value).toBe('Start Title Two')
    expect(c2.captionInput.value).toBe('Start Caption Two')

    // Now late answer for Clip 1 resolves while Clip 2 is open
    await act(async () => {
      saveGate.resolve(true)
    })
    await settle(60)

    expect(c2.titleInput.value).toBe('Start Title Two')
    expect(c2.captionInput.value).toBe('Start Caption Two')
    expect(c2.postNowBtn.disabled).toBe(false)
    expect(text(panel2)).not.toContain('LATE EDITOR 1')
  })

  it('in Post tab: switching to Clip 2 while post-now is still in flight on Clip 1 does not mark Clip 2 posted', async () => {
    const postGate = deferred<any>()
    const { user, panel } = await openEditorPostTab({
      clipRowTitle: 'Item One',
      prepare: f => {
        const origPost = f.answers['post-now']
        f.answers['post-now'] = (fl: Record<string, string>) => {
          if (fl.clip === 'c_one') return postGate.promise.then(() => origPost(fl))
          return origPost(fl)
        }
      }
    })
    const c = panelControls(panel)
    await user.click(c.postNowBtn)
    await settle(20)

    // Leave Clip 1 and open Clip 2 Post tab while Clip 1 post-now is still on its way
    await user.click(screen.getByRole('button', { name: /← Back/i }))
    await settle(60)
    await openInEditor(user, 'Item Two')
    await settle(80)
    await user.click(screen.getByRole('tab', { name: /^Post$/i }))
    await settle(60)

    const panel2 = screen.getByRole('region', { name: /post caption and publishing/i })
    const c2 = panelControls(panel2)
    expect(c2.postNowBtn.disabled).toBe(false)

    // Clip 1 post-now finishes late while Clip 2 is on screen
    await act(async () => {
      postGate.resolve(true)
    })
    await settle(60)

    expect(c2.titleInput.value).toBe('Start Title Two')
    expect(c2.postNowBtn.disabled).toBe(false)
    expect(text(panel2)).not.toContain('POSTED901')
  })
})
