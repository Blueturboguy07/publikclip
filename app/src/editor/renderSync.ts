import { clipSet, getEditContext, renderClip, saveClipEdits } from './bridge'
import type { EditContext, EditState } from './types'

export interface BotSyncState {
  state: 'idle' | 'syncing' | 'ok' | 'error'
  clipId?: string
  editHash: string | null
  reason?: string
}

export interface ClipRenderState {
  status: 'idle' | 'rendering' | 'done' | 'failed'
  progress: string
  error: string | null
  renderedPath: string | null
  renderedEditHash: string | null
  diskEditHash: string | null
  hasSavedEdit: boolean
  stillCurrent: boolean
  runId: number
  startedRev: number
}

type ClipSyncListener = () => void

const editRevs = new Map<string, number>()
const pendingSaves = new Map<string, Promise<void>>()
const syncSeqs = new Map<string, number>()
const botSyncStates = new Map<string, BotSyncState>()
const inFlightSyncs = new Map<string, { clipId: string; editHash: string; promise: Promise<boolean> }>()
const renderStates = new Map<string, ClipRenderState>()
const renderUnlistens = new Map<string, () => void>()
const listeners = new Map<string, Set<ClipSyncListener>>()
let nextRunId = 1

export function clipKey(jobId: string, clipIndex: number): string {
  return `${jobId}:${clipIndex}`
}

function notify(key: string): void {
  const subs = listeners.get(key)
  if (!subs) return
  for (const fn of [...subs]) {
    fn()
  }
}

export function subscribeClipSync(jobId: string, clipIndex: number, fn: ClipSyncListener): () => void {
  const key = clipKey(jobId, clipIndex)
  let set = listeners.get(key)
  if (!set) {
    set = new Set()
    listeners.set(key, set)
  }
  set.add(fn)
  return () => {
    const cur = listeners.get(key)
    if (!cur) return
    cur.delete(fn)
    if (cur.size === 0) listeners.delete(key)
  }
}

function waitForClipRender(jobId: string, clipIndex: number): Promise<ClipRenderState | null> {
  const current = getClipRenderState(jobId, clipIndex)
  if (current?.status !== 'rendering') return Promise.resolve(current)
  return new Promise((resolve) => {
    const unsubscribe = subscribeClipSync(jobId, clipIndex, () => {
      const next = getClipRenderState(jobId, clipIndex)
      if (next?.status === 'rendering') return
      unsubscribe()
      resolve(next)
    })
  })
}

export function persistClipEdit(jobId: string, clipIndex: number, edit: EditState): Promise<void> {
  const key = clipKey(jobId, clipIndex)
  const save = (pendingSaves.get(key) ?? Promise.resolve())
    .catch(() => {})
    .then(() => saveClipEdits(jobId, clipIndex, edit))
  pendingSaves.set(key, save)
  const clear = () => {
    if (pendingSaves.get(key) === save) pendingSaves.delete(key)
  }
  void save.then(clear, clear)
  return save
}

export function getEditRev(jobId: string, clipIndex: number): number {
  return editRevs.get(clipKey(jobId, clipIndex)) ?? 0
}

export function getBotSyncState(jobId: string, clipIndex: number): BotSyncState {
  return botSyncStates.get(clipKey(jobId, clipIndex)) ?? { state: 'idle', editHash: null }
}

/** A clip just sent to the bot is the bot's copy of this edit. */
export function noteBotCopy(jobId: string, clipIndex: number, clipId: string, editHash: string | null): void {
  botSyncStates.set(clipKey(jobId, clipIndex), { state: 'ok', clipId, editHash })
}

export function getClipRenderState(jobId: string, clipIndex: number): ClipRenderState | null {
  return renderStates.get(clipKey(jobId, clipIndex)) ?? null
}

/**
 * Record an edit mutation for a clip. Increments its module-level revision and
 * invalidates any prior `use_edit` acknowledgement for that clip.
 */
export function noteClipEdit(jobId: string, clipIndex: number): void {
  const key = clipKey(jobId, clipIndex)
  editRevs.set(key, (editRevs.get(key) ?? 0) + 1)
  syncSeqs.set(key, (syncSeqs.get(key) ?? 0) + 1)
  inFlightSyncs.delete(key)
  botSyncStates.set(key, { state: 'idle', editHash: null })
  notify(key)
}

/**
 * Send `clip-set --action use_edit` for a bot clip and record the result keyed
 * by `(jobId, clipIndex)` and `editHash`. Safe to repeat and lives outside any
 * React component lifecycle.
 */
export function syncBotEdit(
  jobId: string,
  clipIndex: number,
  clipId: string,
  editHash: string
): Promise<boolean> {
  const key = clipKey(jobId, clipIndex)
  const existing = inFlightSyncs.get(key)
  if (existing && existing.clipId === clipId && existing.editHash === editHash) {
    return existing.promise
  }

  const seq = (syncSeqs.get(key) ?? 0) + 1
  syncSeqs.set(key, seq)
  const startedRev = editRevs.get(key) ?? 0
  botSyncStates.set(key, {
    state: 'syncing',
    clipId,
    editHash,
    reason: 'Updating bot with edited clip...'
  })
  notify(key)

  const promise = (async () => {
    const syncRes = await clipSet(clipId, 'use_edit')
    if (syncSeqs.get(key) !== seq || (editRevs.get(key) ?? 0) !== startedRev) {
      return false
    }
    inFlightSyncs.delete(key)
    if (syncRes.ok) {
      botSyncStates.set(key, { state: 'ok', clipId, editHash })
      notify(key)
      return true
    }
    botSyncStates.set(key, {
      state: 'error',
      clipId,
      editHash,
      reason:
        syncRes.error ||
        syncRes.message ||
        syncRes.code ||
        'Bot could not accept edited clip.'
    })
    notify(key)
    return false
  })()

  inFlightSyncs.set(key, { clipId, editHash, promise })
  return promise
}

/**
 * Start rendering a clip and, once finished and still current on disk, tell the
 * bot via `use_edit`. Runs at module level so clip switches or closing the
 * editor mid-render never drop the render listener or `use_edit` call.
 */
export async function startClipRender(opts: {
  jobId: string
  clipIndex: number
  clipId?: string | null
  edit: EditState
}): Promise<void> {
  const { jobId, clipIndex, clipId, edit } = opts
  const key = clipKey(jobId, clipIndex)
  const startedRev = editRevs.get(key) ?? 0
  const runId = nextRunId++

  renderUnlistens.get(key)?.()
  renderUnlistens.delete(key)

  syncSeqs.set(key, (syncSeqs.get(key) ?? 0) + 1)
  inFlightSyncs.delete(key)
  botSyncStates.set(key, { state: 'idle', editHash: null })

  renderStates.set(key, {
    status: 'rendering',
    progress: 'Starting render...',
    error: null,
    renderedPath: null,
    renderedEditHash: null,
    diskEditHash: null,
    hasSavedEdit: true,
    stillCurrent: false,
    runId,
    startedRev
  })
  notify(key)

  try {
    await persistClipEdit(jobId, clipIndex, edit)
    if (renderStates.get(key)?.runId !== runId) return

    let un: (() => void) | null = null
    let finished = false
    const stopListener = () => {
      finished = true
      un?.()
      un = null
      if (renderStates.get(key)?.runId === runId) {
        renderUnlistens.delete(key)
      }
    }

    const returnedUn = await renderClip(jobId, clipIndex, (ev) => {
      const cur = renderStates.get(key)
      if (!cur || cur.runId !== runId) return
      if (ev.event === 'progress') {
        renderStates.set(key, {
          ...cur,
          status: 'rendering',
          progress: ev.message || 'Rendering clip...'
        })
        notify(key)
        return
      }
      if (ev.event === 'result') {
        stopListener()
        if (!ev.ok) {
          renderStates.set(key, {
            ...cur,
            status: 'failed',
            error: ev.error || 'Render failed without a reason.'
          })
          notify(key)
          return
        }
        const outPath = ev.output?.path ?? null
        const outHash = ev.output?.edit_hash ?? null
        void (async () => {
          let stillCurrent = (editRevs.get(key) ?? 0) === startedRev
          let diskHash: string | null = outHash
          let hasSavedEdit = true
          try {
            const fresh = await getEditContext(jobId, clipIndex)
            if (fresh.ok) {
              if (fresh.edit_hash) diskHash = fresh.edit_hash
              if (fresh.has_saved_edit !== undefined) hasSavedEdit = Boolean(fresh.has_saved_edit)
              if (fresh.render_current === false) stillCurrent = false
              else if (outHash && fresh.edit_hash && fresh.edit_hash !== outHash) stillCurrent = false
            }
          } catch {
            // Keep in-memory revision check if context re-read fails.
          }
          if ((editRevs.get(key) ?? 0) !== startedRev) {
            stillCurrent = false
          }
          if (renderStates.get(key)?.runId !== runId) return

          renderStates.set(key, {
            status: 'done',
            progress: stillCurrent ? 'Render complete' : 'Edited during render. Render again.',
            error: null,
            renderedPath: outPath,
            renderedEditHash: outHash,
            diskEditHash: diskHash,
            hasSavedEdit,
            stillCurrent,
            runId,
            startedRev
          })
          notify(key)

          if (stillCurrent && clipId && hasSavedEdit && diskHash) {
            void syncBotEdit(jobId, clipIndex, clipId, diskHash)
          }
        })()
      }
    })

    if (finished || renderStates.get(key)?.runId !== runId) {
      returnedUn()
    } else {
      un = returnedUn
      renderUnlistens.set(key, returnedUn)
    }
  } catch (err) {
    renderUnlistens.get(key)?.()
    renderUnlistens.delete(key)
    const cur = renderStates.get(key)
    if (cur && cur.runId === runId) {
      renderStates.set(key, {
        ...cur,
        status: 'failed',
        error: err instanceof Error ? err.message : String(err)
      })
      notify(key)
    }
  }
}

/** Queue for and Post now read the same current render and wait for the same bot acknowledgement. */
export async function preparePostingRender({
  jobId,
  clipIndex,
  clipId,
  postNow,
  expectedRev,
  forceRender,
  editorIsCurrent,
  beforeRender,
  onContext
}: {
  jobId: string
  clipIndex: number
  clipId: string
  postNow: boolean
  expectedRev?: number
  forceRender?: EditState
  editorIsCurrent?: () => boolean
  beforeRender?: () => void
  onContext?: (context: EditContext) => void
}): Promise<string> {
  const rev = expectedRev ?? getEditRev(jobId, clipIndex)
  const verifySelection = () => {
    if (editorIsCurrent?.() === false || getEditRev(jobId, clipIndex) !== rev) {
      throw new Error('The clip changed. Try again.')
    }
  }
  const waitForRender = async () => {
    const run = await waitForClipRender(jobId, clipIndex)
    verifySelection()
    if (run?.status === 'failed') throw new Error(run.error || 'Could not render the clip.')
    if (run?.status !== 'done' || !run.stillCurrent) throw new Error('The clip changed. Try again.')
  }

  verifySelection()
  const activeRender = getClipRenderState(jobId, clipIndex)
  const renderingCurrentEdit = activeRender?.status === 'rendering' && activeRender.startedRev === rev
  if (postNow && activeRender?.status === 'rendering') {
    if (renderingCurrentEdit) await waitForRender()
    else await waitForClipRender(jobId, clipIndex)
  }
  await pendingSaves.get(clipKey(jobId, clipIndex))
  verifySelection()
  let fresh = await getEditContext(jobId, clipIndex, postNow)
  verifySelection()
  if (postNow && fresh.ok && (!fresh.rendered_path || fresh.render_current === false ||
      (forceRender && !renderingCurrentEdit))) {
    if (getClipRenderState(jobId, clipIndex)?.status !== 'rendering') {
      beforeRender?.()
      await startClipRender({ jobId, clipIndex, edit: forceRender ?? fresh.edit })
    }
    await waitForRender()
    fresh = await getEditContext(jobId, clipIndex, true)
    verifySelection()
  }
  onContext?.(fresh)
  if (!fresh.ok || !fresh.rendered_path || fresh.render_current === false) throw new Error('Render first.')
  if (postNow && !fresh.render_sha256) throw new Error('Could not check the rendered video.')
  if (fresh.has_saved_edit) {
    const diskHash = fresh.edit_hash
    if (!diskHash) throw new Error('Render first.')
    const sync = getBotSyncState(jobId, clipIndex)
    if (sync.state !== 'ok' || sync.clipId !== clipId || sync.editHash !== diskHash) {
      const synced = await syncBotEdit(jobId, clipIndex, clipId, diskHash)
      verifySelection()
      if (!synced) throw new Error(getBotSyncState(jobId, clipIndex).reason || 'Could not update the clip in the bot.')
    }
  }
  return fresh.render_sha256 ?? ''
}
