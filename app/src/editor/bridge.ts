import { invoke } from '@tauri-apps/api/core'
import { listen } from '@tauri-apps/api/event'
import { api } from '../api'
import type { ViewsListResponse, ViewsRefreshResponse, ViewsSort } from '../desk/types'
import type { AudioItem, AudioKeysStatus, LibraryItem, OnlineAudioResult, PipelineEvent } from '../types'
import {
  mockAudioAddOnline,
  mockAudioKeys,
  mockAudioList,
  mockAudioRemove,
  mockAudioSearchOnline,
  mockBotApp,
  mockExportClip,
  mockGetEditContext,
  mockRenderClip,
  mockSaveClipEdits,
  mockSuggestAudio,
  mockSuggestVisuals
} from './mock'
import type {
  BridgeAccount,
  BridgeClipJobResponse,
  BridgeClipSetResponse,
  BridgeStatusResponse,
  ClipAction,
  EditContext,
  EditState,
  RenderProgressEvent
} from './types'

/**
 * Single bridge boundary for the Editor UI and Clips actions.
 *
 * In the desktop app (Tauri runtime present), bridge verbs call
 * `invoke('bot_app', { verb, args })` returning the contract JSON (ED9).
 * In a plain browser preview, the stateful mock handles every verb with
 * the exact same JSON shape.
 */
export function isTauriRuntime(): boolean {
  return typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window
}

export async function botApp<T>(verb: string, args: string[] = []): Promise<T> {
  if (!isTauriRuntime()) {
    return (await mockBotApp(verb, args)) as T
  }
  try {
    return await invoke<T>('bot_app', { verb, args })
  } catch (err) {
    return {
      ok: false,
      code: 'bridge_error',
      error: err instanceof Error ? err.message : String(err)
    } as T
  }
}

export async function getBotStatus(): Promise<BridgeStatusResponse> {
  return botApp<BridgeStatusResponse>('status', [])
}

export async function getConnectedAccounts(): Promise<{
  accounts: BridgeAccount[]
  error: string | null
}> {
  const res = await getBotStatus()
  if (!res.ok) {
    return {
      accounts: [],
      error: res.error ?? res.message ?? 'Could not read connected accounts.'
    }
  }
  const connected = (res.accounts ?? []).filter((a) => a.state === 'connected')
  return { accounts: connected, error: null }
}

export async function clipJob(clipId: string): Promise<BridgeClipJobResponse> {
  return botApp<BridgeClipJobResponse>('clip-job', ['--id', clipId])
}

export async function clipSet(
  clipId: string,
  action: ClipAction,
  account?: string
): Promise<BridgeClipSetResponse> {
  const args = ['--id', clipId, '--action', action]
  if (account) args.push('--account', account)
  return botApp<BridgeClipSetResponse>('clip-set', args)
}

export function mediaUrl(path: string): string {
  if (!path) return ''
  if (path.startsWith('data:') || path.startsWith('http://') || path.startsWith('https://') || path.startsWith('/mock-media/')) {
    return path
  }
  return isTauriRuntime() ? api.fileUrl(path) : path
}

export async function getEditContext(jobId: string, clipIndex: number, withRenderHash = false): Promise<EditContext> {
  if (!isTauriRuntime()) {
    return mockGetEditContext(jobId, clipIndex)
  }
  return invoke<EditContext>('edit_tool', {
    args: ['context', jobId, String(clipIndex), ...(withRenderHash ? ['--render-sha256'] : [])]
  })
}

export async function saveClipEdits(jobId: string, clipIndex: number, edit: EditState): Promise<void> {
  if (!isTauriRuntime()) {
    await mockSaveClipEdits(jobId, clipIndex, edit)
    return
  }
  await invoke('save_clip_edits', { jobId, edits: { [String(clipIndex)]: edit } })
}

export async function renderClip(
  jobId: string,
  clipIndex: number,
  onEvent: (ev: RenderProgressEvent) => void
): Promise<() => void> {
  if (!isTauriRuntime()) {
    void mockRenderClip(jobId, clipIndex, onEvent)
    return () => {}
  }
  let unlisten: (() => void) | null = null
  unlisten = await listen<(RenderProgressEvent | { event: 'exited' }) & {
    stage?: string
    edit_render?: { job_id: string; clip: string } | null
  }>('pipeline-event', ({ payload }) => {
    if (payload.stage === 'bootstrap') return
    if (payload.edit_render !== undefined &&
        (payload.edit_render?.job_id !== jobId || payload.edit_render?.clip !== String(clipIndex))) return
    if (payload.event === 'exited') {
      onEvent({ event: 'result', ok: false, error: 'Render stopped before finishing.' })
    } else {
      onEvent(payload)
    }
  })
  try {
    await invoke('run_edit_render', { jobId, clip: clipIndex })
  } catch (err) {
    unlisten()
    throw err
  }
  return () => {
    unlisten?.()
  }
}

export async function suggestVisuals(
  jobId: string,
  clipIndex: number,
  prefer: 'pexels' | 'gemini'
): Promise<{ ok: boolean; edit?: EditState; error?: string }> {
  if (!isTauriRuntime()) {
    return mockSuggestVisuals(jobId, clipIndex, prefer)
  }
  return invoke<{ ok: boolean; edit?: EditState; error?: string }>('edit_tool', {
    args: ['suggest-visuals', jobId, String(clipIndex), '--prefer', prefer]
  })
}

export async function suggestAudio(
  jobId: string,
  clipIndex: number
): Promise<{ ok: boolean; audio: AudioItem[]; error?: string }> {
  if (!isTauriRuntime()) {
    return mockSuggestAudio()
  }
  return api.audioSuggest(jobId, clipIndex)
}

export async function audioList(
  kind?: 'music' | 'sfx',
  query?: string
): Promise<{ ok: boolean; items: LibraryItem[] }> {
  if (!isTauriRuntime()) {
    return mockAudioList(kind, query)
  }
  return api.audioList(kind, query)
}

export async function audioKeys(): Promise<AudioKeysStatus> {
  if (!isTauriRuntime()) {
    return mockAudioKeys()
  }
  return api.audioKeysStatus()
}

export async function audioSearchOnline(
  query: string,
  kind: 'music' | 'sfx',
  cc0Only: boolean
): Promise<{ ok: boolean; results: OnlineAudioResult[]; error?: string }> {
  if (!isTauriRuntime()) {
    return mockAudioSearchOnline(query, kind, cc0Only)
  }
  const source = kind === 'sfx' ? 'freesound' : 'jamendo'
  return api.audioSearch(query, source, kind, undefined, !cc0Only)
}

export async function audioAddOnline(
  item: OnlineAudioResult
): Promise<{ ok: boolean; item?: LibraryItem; error?: string }> {
  if (!isTauriRuntime()) {
    return mockAudioAddOnline(item)
  }
  return api.audioFetch(item.source, item.source_id)
}

export async function audioRemove(id: string): Promise<{ ok: boolean }> {
  if (!isTauriRuntime()) {
    return mockAudioRemove(id)
  }
  return api.audioRemove(id)
}

export async function audioImport(
  paths: string[],
  kind: 'auto' | 'music' | 'sfx'
): Promise<{ ok: boolean; items: LibraryItem[]; error?: string }> {
  if (!isTauriRuntime()) {
    const items: LibraryItem[] = paths.map((p, idx) => ({
      id: `lib_imp_${Date.now().toString(36)}_${idx}`,
      name: p.split(/[\\/]/).pop() || 'Imported clip',
      kind: kind === 'sfx' ? 'sfx' : 'music',
      path: p,
      duration: 6,
      tags: [],
      bpm: null,
      licence: 'local',
      attribution: null,
      source: 'local',
      source_id: null,
      source_url: null,
      added_at: new Date().toISOString()
    }))
    return { ok: true, items }
  }
  return api.audioImport(paths, kind)
}

export async function audioSaveKey(service: 'freesound' | 'jamendo', value: string): Promise<boolean> {
  if (!isTauriRuntime()) return Boolean(value.trim())
  return service === 'freesound' ? api.saveFreesoundKey(value) : api.saveJamendoKey(value)
}

export async function audioBootstrap(onProgress: (msg: string, done: boolean) => void): Promise<() => void> {
  if (!isTauriRuntime()) {
    onProgress('Downloading starter pack...', false)
    setTimeout(() => onProgress('Starter pack ready', true), 180)
    return () => {}
  }
  let lastProgress = ''
  let un: (() => void) | null = null
  let finished = false
  un = await listen<PipelineEvent>('pipeline-event', ({ payload }) => {
    // A process that could not start or that crashed names no stage.
    const died = !payload.run && (payload.event === 'exited' || payload.ok === false)
    if (payload.stage !== 'bootstrap' && !died) return
    if (payload.event === 'progress') {
      lastProgress = payload.message ?? ''
      onProgress(lastProgress, false)
    } else {
      finished = true
      un?.()
      // After a good end the last progress line stays: how many items came.
      onProgress(
        payload.ok ? lastProgress || 'Starter pack ready' : payload.error ?? 'The download stopped. Try again.',
        true
      )
    }
  })
  try {
    await api.runAudioBootstrap()
  } catch (e) {
    finished = true
    un?.()
    throw e
  }
  return () => {
    if (!finished) {
      finished = true
      un?.()
    }
  }
}

export async function exportClip(path: string, title?: string): Promise<string> {
  if (!isTauriRuntime()) {
    return mockExportClip(path, title)
  }
  return api.exportClip(path, title)
}

export async function viewsList(opts?: {
  account?: string | null
  offset?: number
  limit?: number
  sort?: ViewsSort
}): Promise<ViewsListResponse> {
  const args: string[] = []
  if (opts?.account) args.push('--account', opts.account)
  if (opts?.offset !== undefined) args.push('--offset', String(opts.offset))
  if (opts?.limit !== undefined) args.push('--limit', String(opts.limit))
  if (opts?.sort) args.push('--sort', opts.sort)
  return botApp<ViewsListResponse>('views-list', args)
}

export async function viewsRefresh(account?: string | null): Promise<ViewsRefreshResponse> {
  const args = account ? ['--account', account] : []
  return botApp<ViewsRefreshResponse>('views-refresh', args)
}

export async function viewsRefreshStatus(): Promise<ViewsRefreshResponse> {
  return botApp<ViewsRefreshResponse>('views-refresh-status', [])
}
