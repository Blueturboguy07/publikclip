import type { AudioItem } from '../types'
import type { RawStatus } from '../desk/types'

export type ClipAction = 'approve' | 'hold' | 'drop' | 'retry' | 'post_next' | 'use_edit'

export interface BridgeAccount {
  id: string
  platform: 'youtube' | 'instagram' | 'tiktok' | string
  handle: string | null
  state: 'connected' | 'sign_in_again' | 'paused' | 'blocked' | 'not_connected' | 'wrong_account' | string
  state_why: string | null
  active: boolean
  posting: boolean
  posts_today: number | null
  daily_cap: number | null
  views: number | null
  next_slot_at: string | null
  last_checked_at: string | null
}

export interface BridgeBotState {
  installed: boolean
  running: boolean
  pid: number | null
  posting_on: boolean
}

export type BridgeError = {
  ok: false
  code?: string
  error?: string
  message?: string
}

export type BridgeStatusResponse =
  | {
      ok: true
      bot: BridgeBotState
      llm: string | null
      accounts: BridgeAccount[]
      desk: RawStatus | null
    }
  | BridgeError

export type BridgeClipJobResponse =
  | {
      ok: true
      job_id: string
      clip_index: number
      path?: string | null
    }
  | BridgeError

export type BridgeClipSetResponse =
  | {
      ok: true
      clip_id?: string
      action?: ClipAction
      state?: string
      account?: string | null
      message?: string
    }
  | BridgeError

export interface WordItem {
  word: string
  start: number
  end: number
  speaker?: number
}

export interface CutItem {
  start: number
  end: number
  kept: boolean
  reason: string
}

export interface OverlayItem {
  id: string
  query: string
  source: string
  image_path: string
  start: number
  end: number
  x: number
  y: number
  scale: number
  animation: string
  phrase: string
}

export interface HeadlineState {
  text: string
  enabled: boolean
  start: number
  end: number
}

export interface EditState {
  start: number
  end: number
  caption_preset: string | null
  camera_mode: string | null
  remove_dead_space: boolean
  disabled_cuts: number[]
  overlays: OverlayItem[]
  audio: AudioItem[]
  /** Stored in clip_edits.json and burned into the finished video via ASS during render. */
  headline?: HeadlineState
}

export interface EditContext {
  ok: boolean
  error?: string
  window: { start: number; end: number }
  media_path: string
  probe: { width: number; height: number }
  trajectory: { fps: number; frames: number[][] } | null
  edit: EditState
  words: WordItem[]
  rms: number[]
  rms_grid: number
  events: { type: string; start: number; end: number }[]
  auto_cuts: CutItem[]
  run_caption_preset: string
  has_saved_edit?: boolean
  rendered_path?: string | null
  edit_hash?: string | null
  rendered_edit_hash?: string | null
  render_current?: boolean
}

export type EditorTab = 'captions' | 'headline' | 'sound' | 'crop' | 'trim'

export type EditorStatus =
  | { kind: 'ready'; detail?: string }
  | { kind: 'saved'; detail?: string }
  | { kind: 'saving'; detail?: string }
  | { kind: 'rendering'; detail: string }
  | { kind: 'failed'; detail: string }

export interface RenderProgressEvent {
  event: 'progress' | 'result'
  message?: string
  ok?: boolean
  error?: string
  output?: { path?: string; duration?: number; edit_hash?: string; edited?: boolean }
}
