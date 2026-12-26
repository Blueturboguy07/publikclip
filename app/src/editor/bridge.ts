import { invoke } from '@tauri-apps/api/core'
import { listen } from '@tauri-apps/api/event'
import { api } from '../api'
import type { AudioItem, AudioKeysStatus, LibraryItem, OnlineAudioResult } from '../types'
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

export async function getEditContext(jobId: string, clipIndex: number): Promise<EditContext> {
  if (!isTauriRuntime()) {
    return mockGetEditContext(jobId, clipIndex)
  }
  return invoke<EditContext>('edit_tool', { args: ['context', jobId, String(clipIndex)] })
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
  unlisten = await listen<RenderProgressEvent>('pipeline-event', ({ payload }) => {
    onEvent(payload)
  })
  await invoke('run_edit_render', { jobId, clip: clipIndex })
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
  const un = await listen<{ event: string; message?: string }>('pipeline-event', ({ payload }) => {
    if (payload.event === 'progress') onProgress(payload.message ?? '', false)
    if (payload.event === 'result') onProgress('Starter pack ready', true)
  })
  await api.runAudioBootstrap()
  return un
}

export async function exportClip(path: string, title?: string): Promise<string> {
  if (!isTauriRuntime()) {
    return mockExportClip(path, title)
  }
  return api.exportClip(path, title)
}
