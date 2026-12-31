// @vitest-environment jsdom
// UX93: one queued copy.
// After a Studio clip was sent to the bot from the editor, changing, rendering,
// and queueing again updates that same clip and queues it for the chosen account.
// It never sends a second copy via clip-queue.
import { cleanup, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  atMinutesAgo,
  goTab,
  installUxBBridge,
  makeBaseDesk,
  makeDefaultEditState,
  makeEditContext,
  open,
  settle,
  withAccounts
} from './ux-b-kit'
import type { JobResults, JobSummary } from '../src/types'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function makeJob(id = '20261228_110000_rv93'): JobSummary {
  return {
    id,
    title: 'RV93 Studio Clip Session',
    ingested: true,
    rendered: true,
    source: '/tmp/made-up/rv93.mp4',
    status: 'done',
    started_at: atMinutesAgo(20)
  }
}

function makeResults(jobId = '20261228_110000_rv93'): JobResults {
  return {
    job_id: jobId,
    dir: `/tmp/made-up/${jobId}`,
    ingest: {
      title: 'RV93 Studio Clip Session',
      media_path: '/tmp/made-up/rv93.mp4',
      heatmap: null,
      probe: { duration_sec: 240, width: 1920, height: 1080 }
    },
    score: {
      clips: [
        {
          start: 10,
          end: 35,
          score: 8.9,
          best_platform: 'youtube',
          platform_scores: { youtube: 8.9, instagram: 8.4, tiktok: 8.2 },
          subscores: {},
          adjustments: [],
          signals_fired: ['hook'],
          signals_missing: [],
          confidence: 'high',
          summary: 'Main takeaway clip',
          arousal_pct: 85,
          heatmap_pct: null,
          curve_score: 8.5,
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
          path: '/tmp/made-up/clips/rv93_01.mp4',
          score: 8.9,
          best_platform: 'youtube',
          duration: 25,
          words: 50,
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

describe('UX93 one queued copy after send, change, render, queue again', () => {
  it('send -> change -> render -> queue again updates the existing bot clip and never sends a second clip-queue copy', async () => {
    const job = makeJob()
    const results = makeResults(job.id)
    const ctx = makeEditContext({
      edit: makeDefaultEditState({ start: 10, end: 35, caption_preset: 'classic' }),
      rendered_path: '/tmp/made-up/clips/rv93_01.mp4',
      has_saved_edit: false,
      edit_hash: 'hash-initial',
      rendered_edit_hash: 'hash-initial',
      render_current: true
    })

    let emitEvent!: (ev: string, payload: unknown) => Promise<void>
    let editContextsStore!: Record<string, ReturnType<typeof makeEditContext>>
    const accounts = [
      { id: 'acc_yt', platform: 'youtube', handle: 'zz_yt_main', state: 'connected', posting: true },
      { id: 'acc_ig', platform: 'instagram', handle: 'zz_ig_second', state: 'connected', posting: true }
    ]

    const { fake, user } = await open({}, f => {
      withAccounts(accounts)(f)
      f.state.desk = makeBaseDesk()
      const kit = installUxBBridge(f, {
        jobs: [job],
        jobResults: { [job.id]: results },
        editContexts: { [`${job.id}:0`]: ctx, [job.id]: ctx }
      })
      emitEvent = kit.emitTauriEvent
      editContextsStore = kit.editContextsStore

      f.answers['run_edit_render'] = async () => {
        const cur = editContextsStore[`${job.id}:0`]
        const nextHash = cur?.edit_hash || 'hash-after-render-2'
        if (cur) {
          cur.has_saved_edit = true
          cur.edit_hash = nextHash
          cur.rendered_edit_hash = nextHash
          cur.render_current = true
          cur.rendered_path = '/tmp/made-up/clips/rv93_01_edited.mp4'
        }
        // Emit render result on the Tauri pipeline-event channel
        setTimeout(() => {
          void emitEvent('pipeline-event', {
            edit_render: { job_id: job.id, clip: '0' },
            event: 'result',
            ok: true,
            output: {
              path: '/tmp/made-up/clips/rv93_01_edited.mp4',
              duration: 25,
              edit_hash: nextHash,
              edited: true
            }
          })
        }, 10)
        return null
      }
    })

    await goTab(user, 'Studio')
    await settle(60)
    await user.click(screen.getByRole('button', { name: /^RV93 Studio Clip Session/i }))
    await settle(80)

    // Step 1: Send to bot from the editor (makes copy #1)
    const sendBtn = screen.getByRole('button', { name: /send to /i })
    await user.click(sendBtn)
    await settle(80)

    expect(fake.of('clip-queue')).toHaveLength(1)
    const createdClipId = fake.state.desk.stored_clips[0]?.clip_id
    expect(createdClipId).toBeTruthy()

    // Step 2: Change the clip in the same open editor
    const headlineTab = screen.getByRole('tab', { name: /^Headline$/i })
    await user.click(headlineTab)
    await settle(40)
    const textField = document.querySelector<HTMLInputElement | HTMLTextAreaElement>(
      'input[type="text"], input:not([type]), textarea'
    )
    expect(textField).toBeTruthy()
    await user.type(textField!, 'Updated hook headline')
    await settle(40)

    // Step 3: Render the changed clip
    const renderBtn = screen.getByRole('button', { name: /^Render$/i })
    await user.click(renderBtn)
    await settle(150)
    expect(fake.other.some((c: any) => c.cmd === 'run_edit_render')).toBe(true)

    // Step 4: Choose account (acc_ig) and click the queue button again on the same open clip
    const selects = [...document.querySelectorAll('select')] as HTMLSelectElement[]
    const accSelect = selects.find(s => [...s.options].some(o => o.value === 'acc_ig'))
    if (accSelect) {
      await user.selectOptions(accSelect, 'acc_ig')
      await settle(30)
    }

    const queueAgainBtn =
      screen.queryByRole('button', { name: /queue for/i }) ??
      screen.queryByRole('button', { name: /send to /i })
    expect(queueAgainBtn).toBeTruthy()
    await user.click(queueAgainBtn!)
    await settle(80)

    // UX93: Exactly ONE clip-queue copy was ever made
    expect(fake.of('clip-queue')).toHaveLength(1)

    // The existing clip was updated (use_edit) and queued (post_next) for the chosen account
    const clipSetCalls = fake.of('clip-set').map((c: any) => fake.flags(c.args))
    expect(
      clipSetCalls.some((fl: any) => fl.id === createdClipId && fl.action === 'use_edit'),
      `expected use_edit for ${createdClipId}, got: ${JSON.stringify(clipSetCalls)}`
    ).toBe(true)
    const expectedAccount = accSelect ? 'acc_ig' : 'acc_yt'
    expect(
      clipSetCalls.some(
        (fl: any) => fl.id === createdClipId && fl.action === 'post_next' && fl.account === expectedAccount
      ),
      `expected post_next for ${createdClipId} on ${expectedAccount}, got: ${JSON.stringify(clipSetCalls)}`
    ).toBe(true)
  })
})
