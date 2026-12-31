import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { DragEvent, ReactNode } from 'react'
import { revealItemInDir } from '@tauri-apps/plugin-opener'
import { bot } from '../api'
import '../desk/ux-b.css'
import { Icon, platformIcon } from '../desk/ui'
import { noteError, opened } from '../report'
import AudioPanel from './AudioPanel'
import { ClipCaptionAndPostPanel } from './ClipCaptionAndPostPanel'
import {
  audioList,
  clipSet,
  exportClip,
  getConnectedAccounts,
  getEditContext,
  isTauriRuntime,
  mediaUrl,
  saveClipEdits,
  suggestAudio,
  suggestVisuals
} from '../editor/bridge'
import {
  clipKey,
  getBotSyncState,
  noteBotCopy,
  getClipRenderState,
  getEditRev,
  noteClipEdit,
  persistClipEdit,
  preparePostingRender,
  startClipRender,
  subscribeClipSync,
  syncBotEdit,
  type BotSyncState
} from '../editor/renderSync'
import {
  ENGINE_CAMERA_MODES,
  ENGINE_CAPTION_PRESETS,
  ENGINE_OVERLAY_ANIMS,
  HEADLINE_BOX_PAD,
  HEADLINE_CSS_FONT_RATIO,
  HEADLINE_CENTER_Y_PCT,
  HEADLINE_MAX_WIDTH_PCT,
  HEADLINE_PLAY_RES_X,
  isSupportedCaptionPreset,
  HOUSE_CAPTIONS,
  layoutHeadline,
  resolveCaptionPreset
} from '../editor/styles'
import {
  cropAt,
  editPieces,
  layoutLabel,
  pieceAt,
  piecesDuration,
  toOutputTime,
  toSourceTime
} from '../editor/replay'
import type {
  BridgeAccount,
  EditContext,
  EditState,
  EditorStatus,
  EditorTab,
  HeadlineState,
  OverlayItem
} from '../editor/types'
import type { AudioItem, LibraryItem } from '../types'
import '../editor/editor.css'

const ED_ICONS = {
  play: 'M7 5l11 7-11 7z',
  pause: 'M8 5v14M16 5v14',
  redo: 'M15 7l5 5-5 5M20 12H10a5 5 0 0 0 0 8',
  chevron: 'M6 9l6 6 6-6',
  plus: 'M12 5v14M5 12h14'
} as const

function EdIcon({ name }: { name: keyof typeof ED_ICONS }) {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
      <path d={ED_ICONS[name]} />
    </svg>
  )
}

const MAX_HISTORY = 50
const MIN_CLIP_SEC = 3.0

function fmt(t: number): string {
  const safe = Math.max(0, t)
  const m = Math.floor(safe / 60)
  const s = (safe % 60).toFixed(1)
  return `${m}:${s.padStart(4, '0')}`
}

function clamp(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v))
}

interface Props {
  jobId: string
  clipIndex: number
  clipNumber?: number
  clipCount?: number
  onClose: () => void
  onRendered: () => void
  /** Optional metadata supplied by Review or Clips */
  clipId?: string
  clipTitle?: string
  renderedPath?: string | null
  topBarLeft?: ReactNode
  topBarExtra?: ReactNode
  belowTopBar?: ReactNode
}

const TABS: { id: EditorTab; label: string }[] = [
  { id: 'captions', label: 'Captions' },
  { id: 'headline', label: 'Headline' },
  { id: 'sound', label: 'Sound' },
  { id: 'crop', label: 'Crop' },
  { id: 'trim', label: 'Trim' }
]

/** The library name, or for a built-in effect its id in words ("whoosh_in" reads "Whoosh in"). */
function soundName(id: string, item?: LibraryItem): string {
  if (item?.name) return item.name
  const words = id.replace(/[_-]+/g, ' ').trim()
  return words.charAt(0).toUpperCase() + words.slice(1)
}

export default function ClipEditor({
  jobId,
  clipIndex,
  clipNumber,
  clipCount,
  onClose,
  onRendered,
  clipId,
  clipTitle,
  renderedPath,
  topBarLeft,
  topBarExtra,
  belowTopBar
}: Props) {
  const [ctx, setCtx] = useState<EditContext | null>(null)
  const [edit, setEdit] = useState<EditState | null>(null)
  const [past, setPast] = useState<EditState[]>([])
  const [future, setFuture] = useState<EditState[]>([])
  const [tab, setTab] = useState<EditorTab>('captions')
  const [visitedPost, setVisitedPost] = useState<string | null>(null)
  const [status, setStatus] = useState<EditorStatus>({ kind: 'ready' })
  useEffect(() => opened('clip editor'), [])
  useEffect(() => {
    if (status.kind === 'failed') noteError('The clip editor showed an error', status.detail)
  }, [status])
  const [playing, setPlaying] = useState(false)
  const [playhead, setPlayhead] = useState(0)
  const [previewMode, setPreviewMode] = useState<'source' | 'rendered'>('source')
  const [latestRenderedPath, setLatestRenderedPath] = useState<string | null>(renderedPath ?? null)
  const [hasUnrenderedEdits, setHasUnrenderedEdits] = useState(false)
  const [renderRev, setRenderRev] = useState(0)

  const [selectedOv, setSelectedOv] = useState<string | null>(null)
  const [selectedAudio, setSelectedAudio] = useState<string | null>(null)
  const [showAudioLib, setShowAudioLib] = useState(false)
  const [libraryIndex, setLibraryIndex] = useState<Record<string, LibraryItem>>({})
  const [suggesting, setSuggesting] = useState(false)
  const [suggestingAudio, setSuggestingAudio] = useState(false)

  // Connected accounts for "Queue for"
  const [accounts, setAccounts] = useState<BridgeAccount[]>([])
  const [queueAccount, setQueueAccount] = useState('')
  const [accountMenuOpen, setAccountMenuOpen] = useState(false)
  const queueMenuRef = useRef<HTMLDivElement>(null)
  const [queueBusy, setQueueBusy] = useState(false)
  const [queueResult, setQueueResult] = useState<{ ok: boolean; text: string } | null>(null)
  const [queuedClip, setQueuedClip] = useState<{ key: string; id: string } | null>(null)
  const key = clipKey(jobId, clipIndex)
  const shownEditRev = getEditRev(jobId, clipIndex)
  const effectiveClipId = clipId ?? (queuedClip?.key === key ? queuedClip.id : null)
  useEffect(() => {
    if (tab === 'post' && effectiveClipId) setVisitedPost(effectiveClipId)
  }, [tab, effectiveClipId])
  const [hasSavedEdit, setHasSavedEdit] = useState(false)
  const [currentEditHash, setCurrentEditHash] = useState<string | null>(null)
  const [botSync, setBotSync] = useState<BotSyncState>({ state: 'idle', editHash: null })
  const [exportResult, setExportResult] = useState<{ ok: boolean; text: string; path?: string } | null>(null)

  useEffect(() => {
    if (!accountMenuOpen) return
    const onDown = (e: MouseEvent) => {
      if (queueMenuRef.current && !queueMenuRef.current.contains(e.target as Node)) {
        setAccountMenuOpen(false)
      }
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setAccountMenuOpen(false)
    }
    window.addEventListener('mousedown', onDown)
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('mousedown', onDown)
      window.removeEventListener('keydown', onKey)
    }
  }, [accountMenuOpen])

  const [stageSize, setStageSize] = useState({ w: 286, h: 508 })
  const [cropBox, setCropBox] = useState<[number, number, number, number] | null>(null)
  const stageRef = useRef<HTMLDivElement>(null)
  const videoRef = useRef<HTMLVideoElement>(null)
  const tlRef = useRef<HTMLDivElement>(null)
  const ovRailRef = useRef<HTMLDivElement>(null)
  const audRailRef = useRef<HTMLDivElement>(null)
  const activeKeyRef = useRef(clipKey(jobId, clipIndex))
  activeKeyRef.current = clipKey(jobId, clipIndex)
  const onRenderedRef = useRef(onRendered)
  onRenderedRef.current = onRendered
  const handledRenderRunRef = useRef(0)
  useEffect(() => {
    activeKeyRef.current = key
    return () => { activeKeyRef.current = '' }
  }, [key])

  // Synchronize per-clip UI state when switching clips
  useEffect(() => {
    setLatestRenderedPath(renderedPath ?? null)
    setPreviewMode('source')
    setHasUnrenderedEdits(false)
    setHasSavedEdit(false)
    setCurrentEditHash(null)
    setBotSync(getBotSyncState(jobId, clipIndex))
    setQueueBusy(false)
    setQueueResult(null)
    setExportResult(null)
  }, [jobId, clipIndex])

  // Load connected accounts once via bridge
  useEffect(() => {
    let alive = true
    void getConnectedAccounts().then(({ accounts: list }) => {
      if (!alive) return
      setAccounts(list)
      if (list.length > 0) setQueueAccount((cur) => cur || list[0].id)
    })
    return () => {
      alive = false
    }
  }, [])

  const reloadLibraryIndex = useCallback(() => {
    void audioList()
      .then((r) => {
        const idx: Record<string, LibraryItem> = {}
        for (const it of r.items) idx[it.id] = it
        setLibraryIndex(idx)
      })
      .catch(() => {})
  }, [])

  useEffect(() => {
    reloadLibraryIndex()
  }, [reloadLibraryIndex])

  // Subscribe to module-level render and bot use_edit updates for this (jobId, clipIndex) only.
  // Leaving the editor or switching clips unsubscribes UI updates while the render + use_edit
  // continues in renderSync.ts (ED5, ED12).
  useEffect(() => {
    const key = clipKey(jobId, clipIndex)
    const initialRender = getClipRenderState(jobId, clipIndex)
    handledRenderRunRef.current =
      initialRender && initialRender.status !== 'rendering' ? initialRender.runId : 0

    return subscribeClipSync(jobId, clipIndex, () => {
      if (activeKeyRef.current !== key) return
      setBotSync(getBotSyncState(jobId, clipIndex))

      const r = getClipRenderState(jobId, clipIndex)
      if (!r) return
      if (r.status === 'rendering') {
        setStatus({ kind: 'rendering', detail: r.progress || 'Rendering clip...' })
        return
      }
      if (r.runId === handledRenderRunRef.current) return
      handledRenderRunRef.current = r.runId

      if (r.status === 'failed') {
        setStatus({
          kind: 'failed',
          detail: r.error || 'Render failed without a reason.'
        })
        return
      }
      if (r.status === 'done') {
        if (r.renderedPath) setLatestRenderedPath(r.renderedPath)
        setRenderRev((n) => n + 1)
        setHasSavedEdit(r.hasSavedEdit)
        if (r.diskEditHash) setCurrentEditHash(r.diskEditHash)
        if (!r.stillCurrent) {
          setHasUnrenderedEdits(true)
          setStatus({ kind: 'saved', detail: 'Edited during render. Render again.' })
          onRenderedRef.current()
          return
        }
        setHasUnrenderedEdits(false)
        setStatus({ kind: 'ready', detail: 'Render complete' })
        onRenderedRef.current()
      }
    })
  }, [jobId, clipIndex])

  // Load edit context when jobId / clipIndex changes
  useEffect(() => {
    let alive = true
    const key = clipKey(jobId, clipIndex)
    setCtx(null)
    setEdit(null)
    setPast([])
    setFuture([])
    setSelectedOv(null)
    setSelectedAudio(null)
    setStatus({ kind: 'saving', detail: 'Loading clip...' })
    void getEditContext(jobId, clipIndex)
      .then((res) => {
        if (!alive || activeKeyRef.current !== key) return
        if (!res.ok || !res.edit) {
          setStatus({ kind: 'failed', detail: res.error ?? 'Could not load clip editor context.' })
          return
        }
        const rawPreset = res.edit.caption_preset ?? res.run_caption_preset
        const safePreset = isSupportedCaptionPreset(rawPreset)
          ? rawPreset
          : ENGINE_CAPTION_PRESETS[0].id
        // An automatic clip has a caption look and a camera of its own: they stay until the user picks another.
        const own = Boolean(res.automatic_ranges?.length)
        const hydratedEdit: EditState = {
          ...res.edit,
          caption_preset: own && !res.edit.caption_preset ? null : safePreset,
          camera_mode: res.edit.camera_mode ?? (own ? null : 'cut'),
          headline: res.edit.headline ?? {
            text: clipTitle ?? '',
            enabled: false,
            start: 0,
            end: Math.min(3.5, Math.max(1, res.edit.end - res.edit.start))
          }
        }
        const diskRenderedPath = res.rendered_path !== undefined ? res.rendered_path : (renderedPath ?? null)
        const diskCurrent =
          res.render_current !== undefined ? res.render_current : Boolean(diskRenderedPath)
        const diskSavedEdit = Boolean(res.has_saved_edit)
        const diskHash = res.edit_hash ?? null
        const activeRender = getClipRenderState(jobId, clipIndex)

        setLatestRenderedPath(diskRenderedPath)
        setHasUnrenderedEdits(!diskCurrent)
        setHasSavedEdit(diskSavedEdit)
        setCurrentEditHash(diskHash)

        if (activeRender?.status === 'rendering') {
          setBotSync(getBotSyncState(jobId, clipIndex))
          setStatus({ kind: 'rendering', detail: activeRender.progress || 'Rendering clip...' })
        } else {
          if (clipId && diskSavedEdit && diskCurrent && diskHash) {
            void syncBotEdit(jobId, clipIndex, clipId, diskHash)
            setBotSync(getBotSyncState(jobId, clipIndex))
          } else {
            setBotSync({ state: 'idle', editHash: null })
          }
          setStatus({ kind: 'ready' })
        }

        setCtx(res)
        setEdit(hydratedEdit)
        setPlayhead(res.automatic_ranges?.[0]?.[0] ?? hydratedEdit.start)
      })
      .catch((err) => {
        if (!alive || activeKeyRef.current !== key) return
        setStatus({ kind: 'failed', detail: err instanceof Error ? err.message : String(err) })
      })
    return () => {
      alive = false
    }
  }, [jobId, clipIndex, clipTitle, clipId])

  // Measure 9:16 stage so trajectory crop transform stays exact across 960/1280/1600 px
  useEffect(() => {
    const el = stageRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver((entries) => {
      const r = entries[0]?.contentRect
      if (r && r.width > 0 && r.height > 0) {
        setStageSize({ w: r.width, h: r.height })
      }
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [ctx])

  const persistEdit = useCallback(
    async (next: EditState) => {
      const key = clipKey(jobId, clipIndex)
      noteClipEdit(jobId, clipIndex)
      setHasSavedEdit(true)
      setCurrentEditHash(null)
      setHasUnrenderedEdits(true)
      setBotSync({ state: 'idle', editHash: null })
      setExportResult(null)
      setQueueResult(null)
      setStatus({ kind: 'saving', detail: 'Saving...' })
      try {
        await persistClipEdit(jobId, clipIndex, next)
        if (activeKeyRef.current !== key) return
        setStatus({ kind: 'saved', detail: 'Edits saved' })
      } catch (err) {
        if (activeKeyRef.current !== key) return
        setStatus({
          kind: 'failed',
          detail: err instanceof Error ? err.message : String(err)
        })
      }
    },
    [jobId, clipIndex]
  )

  /** Apply an edit change, push previous snapshot to Undo stack, and save. */
  const commitEdit = useCallback(
    (next: EditState, prevOverride?: EditState) => {
      setEdit((current) => {
        const snapshot = prevOverride ?? current
        if (snapshot) {
          setPast((p) => [...p.slice(-(MAX_HISTORY - 1)), structuredClone(snapshot)])
          setFuture([])
        }
        return next
      })
      void persistEdit(next)
    },
    [persistEdit]
  )

  const handleUndo = useCallback(() => {
    if (!edit || past.length === 0) return
    const previous = past[past.length - 1]
    setPast((p) => p.slice(0, -1))
    setFuture((f) => [structuredClone(edit), ...f.slice(0, MAX_HISTORY - 1)])
    setEdit(previous)
    void persistEdit(previous)
  }, [edit, past, persistEdit])

  const handleRedo = useCallback(() => {
    if (!edit || future.length === 0) return
    const next = future[0]
    setFuture((f) => f.slice(1))
    setPast((p) => [...p.slice(-(MAX_HISTORY - 1)), structuredClone(edit)])
    setEdit(next)
    void persistEdit(next)
  }, [edit, future, persistEdit])

  // Keyboard shortcuts: Space play/pause, Left/Right seek, Cmd/Ctrl+Z Undo, Cmd/Ctrl+Shift+Z / Y Redo, Cmd/Ctrl+S Render
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      const target = e.target as HTMLElement | null
      const typing =
        target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT')
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'z') {
        e.preventDefault()
        if (e.shiftKey) handleRedo()
        else handleUndo()
        return
      }
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'y') {
        e.preventDefault()
        handleRedo()
        return
      }
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 's') {
        e.preventDefault()
        if (status.kind !== 'rendering') void handleRender()
        return
      }
      if (!typing && e.code === 'Space') {
        e.preventDefault()
        togglePlay()
        return
      }
      if (!typing && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) {
        const v = videoRef.current
        if (v && Number.isFinite(v.currentTime)) {
          e.preventDefault()
          const step = e.shiftKey ? 5 : 1
          const delta = e.key === 'ArrowRight' ? step : -step
          const next = Math.max(0, v.currentTime + delta)
          v.currentTime = Number.isFinite(v.duration) ? Math.min(v.duration, next) : next
          setPlayhead(v.currentTime)
        }
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  })

  // Keep video synced + live trajectory crop transform
  const updateCropTransform = useCallback(
    (t: number) => {
      const v = videoRef.current
      if (!v || !ctx) return
      if (previewMode === 'rendered') {
        v.style.transform = ''
        v.style.width = '100%'
        v.style.height = '100%'
        return
      }
      const { width: srcW, height: srcH } = ctx.probe
      let x: number
      let y: number
      let w: number
      let h: number
      if (edit?.camera_mode === 'locked' || !ctx.trajectory?.frames?.length) {
        w = Math.round(srcH * (9 / 16))
        h = srcH
        x = Math.round((srcW - w) / 2)
        y = 0
      } else if (ctx.trajectories?.length) {
        ;[x, y, w, h] = cropAt(ctx, t) ?? ctx.trajectory.frames[0]
      } else {
        const frames = ctx.trajectory.frames
        const fi = clamp(
          Math.floor((t - ctx.edit.start) * ctx.trajectory.fps),
          0,
          frames.length - 1
        )
        ;[x, y, w, h] = frames[fi]
      }
      setCropBox([Math.round(x), Math.round(y), Math.round(w), Math.round(h)])
      const scale = stageSize.w / w
      v.style.width = `${srcW}px`
      v.style.height = `${srcH}px`
      v.style.transform = `scale(${scale}) translate(${-x}px, ${-y}px)`
    },
    [ctx, edit?.camera_mode, previewMode, stageSize.w]
  )

  useEffect(() => {
    updateCropTransform(playhead)
  }, [playhead, updateCropTransform])

  // The ranges an automatic clip plays; null for every other clip
  const pieces = useMemo(() => (ctx && edit ? editPieces(ctx, edit) : null), [ctx, edit])
  const pieceRef = useRef(0)

  function sourceTimeOf(renderedTime: number, start: number) {
    return pieces ? toSourceTime(pieces, renderedTime) : start + renderedTime
  }

  // Animation loop while playing
  useEffect(() => {
    if (!ctx || !edit || !playing) return
    let raf = 0
    const tick = () => {
      const v = videoRef.current
      if (v) {
        const t = previewMode === 'rendered' ? sourceTimeOf(v.currentTime, edit.start) : v.currentTime
        if (previewMode === 'source' && pieces) {
          const now = Math.min(pieceRef.current, pieces.length - 1)
          if (t >= pieces[now].end - 0.02) {
            if (now === pieces.length - 1) {
              v.pause()
              setPlaying(false)
              setPlayhead(Math.max(pieces[now].start, pieces[now].end - 0.001))
              return
            }
            pieceRef.current = now + 1
            // Pieces that touch play on without a jump.
            if (Math.abs(pieces[now + 1].start - pieces[now].end) > 0.02) v.currentTime = pieces[now + 1].start
          }
        } else if (previewMode === 'source' && edit.remove_dead_space) {
          for (let i = 0; i < ctx.auto_cuts.length; i++) {
            if (edit.disabled_cuts.includes(i)) continue
            const c = ctx.auto_cuts[i]
            if (t >= c.start && t < c.end - 0.04) {
              v.currentTime = c.end
              break
            }
          }
        }
        if (previewMode === 'source' && !pieces && t >= edit.end) {
          v.pause()
          setPlaying(false)
          setPlayhead(edit.end)
          return
        }
        setPlayhead(t)
        updateCropTransform(t)
      }
      raf = requestAnimationFrame(tick)
    }
    raf = requestAnimationFrame(tick)
    return () => cancelAnimationFrame(raf)
  }, [ctx, edit, pieces, playing, previewMode, updateCropTransform])

  function seekTo(t: number) {
    if (!ctx || !edit) return
    const clamped = clamp(t, ctx.window.start, ctx.window.end)
    setPlayhead(clamped)
    if (pieces) pieceRef.current = pieceAt(pieces, clamped)
    const v = videoRef.current
    if (v) {
      try {
        v.currentTime = previewMode !== 'rendered' ? clamped : pieces ? toOutputTime(pieces, clamped) : Math.max(0, clamped - edit.start)
      } catch {
        // video metadata may not be loaded yet
      }
    }
    updateCropTransform(clamped)
  }

  function togglePlay() {
    const v = videoRef.current
    if (!v || !edit) return
    if (playing) {
      v.pause()
      setPlaying(false)
      return
    }
    if (previewMode === 'source' && pieces) {
      const now = pieceAt(pieces, v.currentTime, pieceRef.current)
      const p = pieces[now]
      const over = now === pieces.length - 1 && v.currentTime >= p.end - 0.08
      pieceRef.current = over ? 0 : now
      if (over) v.currentTime = pieces[0].start
      else if (v.currentTime < p.start || v.currentTime >= p.end) v.currentTime = p.start
    } else if (previewMode === 'source' && (v.currentTime < edit.start || v.currentTime >= edit.end - 0.08)) {
      v.currentTime = edit.start
    }
    void v.play().then(() => setPlaying(true)).catch(() => setPlaying(false))
  }

  // Output duration calculation (ED2)
  const outputDuration = useMemo(() => {
    if (!ctx || !edit) return 0
    if (pieces) return piecesDuration(pieces)
    const raw = Math.max(0, edit.end - edit.start)
    if (!edit.remove_dead_space) return raw
    let cutSec = 0
    ctx.auto_cuts.forEach((c, idx) => {
      if (edit.disabled_cuts.includes(idx)) return
      const s = Math.max(edit.start, c.start)
      const e = Math.min(edit.end, c.end)
      if (e > s) cutSec += e - s
    })
    return Math.max(0.5, raw - cutSec)
  }, [ctx, edit, pieces])

  // Length that headline, visuals and sound are placed on
  const placeDur = !edit ? 0 : pieces ? piecesDuration(pieces) : edit.end - edit.start

  function releaseRenderedPreview() {
    // Release any active playback handle on the rendered output file before ffmpeg
    // replaces it (prevents Windows WebView2 file-lock errors).
    if (previewMode === 'rendered') {
      const v = videoRef.current
      if (v) {
        v.pause()
        v.removeAttribute('src')
        v.load()
      }
      setPlaying(false)
      setPreviewMode('source')
    }
    setQueueResult(null)
  }

  // Render clip (ED5, ED12, ED14)
  async function handleRender() {
    if (!edit || getClipRenderState(jobId, clipIndex)?.status === 'rendering') return
    releaseRenderedPreview()
    await startClipRender({ jobId, clipIndex, clipId: effectiveClipId, edit })
  }

  function prepareEditorPost(targetClipId: string, postNow: boolean): Promise<string> {
    return preparePostingRender({
      jobId,
      clipIndex,
      clipId: targetClipId,
      postNow,
      expectedRev: shownEditRev,
      forceRender: postNow && hasUnrenderedEdits ? edit ?? undefined : undefined,
      editorIsCurrent: () => activeKeyRef.current === key,
      beforeRender: releaseRenderedPreview,
      onContext: (fresh) => {
        setHasUnrenderedEdits(!fresh.ok || !fresh.rendered_path || fresh.render_current === false)
        setHasSavedEdit(Boolean(fresh.has_saved_edit))
        setCurrentEditHash(fresh.edit_hash ?? null)
      }
    })
  }

  async function handleQueueFor() {
    if (!effectiveClipId || !queueAccount) return
    const key = clipKey(jobId, clipIndex)
    const targetAccount = queueAccount
    setQueueBusy(true)
    setQueueResult(null)
    try {
      await prepareEditorPost(effectiveClipId, false)
      const res = await clipSet(effectiveClipId, 'post_next', targetAccount)
      if (activeKeyRef.current !== key) return
      if (res.ok) {
        const acct = accounts.find((a) => a.id === targetAccount)
        const name = acct ? acct.handle || acct.id : targetAccount
        setQueueResult({ ok: true, text: res.message || `Queued next for ${name}` })
      } else {
        setQueueResult({ ok: false, text: res.error || res.message || 'Could not queue clip for account.' })
      }
    } catch (err) {
      if (activeKeyRef.current === key) {
        setQueueResult({ ok: false, text: err instanceof Error ? err.message : String(err) })
      }
    } finally {
      if (activeKeyRef.current === key) setQueueBusy(false)
    }
  }

  // Queue a local Studio clip (without a bot clipId yet) via bot.clipQueue
  async function handleSendToBot() {
    if (!queueAccount || !latestRenderedPath) return
    if (hasUnrenderedEdits) {
      setQueueResult({ ok: false, text: 'Render first.' })
      return
    }
    const targetAccount = queueAccount
    const rev = getEditRev(jobId, clipIndex)
    setQueueBusy(true)
    setQueueResult(null)
    try {
      const fresh = await getEditContext(jobId, clipIndex)
      if (activeKeyRef.current !== key) return
      if (!fresh.ok || !fresh.rendered_path || fresh.render_current === false || getEditRev(jobId, clipIndex) !== rev) {
        setQueueResult({ ok: false, text: 'Render first.' })
        return
      }
      const res = await bot.clipQueue(fresh.rendered_path, targetAccount, {
        title: clipTitle || undefined
      })
      if (activeKeyRef.current !== key) return
      if (res.ok) {
        if (res.clip_id) {
          setQueuedClip({ key, id: res.clip_id })
          noteBotCopy(jobId, clipIndex, res.clip_id, fresh.edit_hash ?? null)
          setBotSync(getBotSyncState(jobId, clipIndex))
          setCurrentEditHash(fresh.edit_hash ?? null)
        }
        const acct = accounts.find((a) => a.id === targetAccount)
        const name = acct ? acct.handle || acct.id : targetAccount
        setQueueResult({ ok: true, text: `Sent to bot for ${name}.` })
      } else {
        setQueueResult({ ok: false, text: res.error || 'Could not queue clip in posting bot.' })
      }
    } catch {
      if (activeKeyRef.current === key) setQueueResult({ ok: false, text: 'Could not reach the posting bot.' })
    } finally {
      if (activeKeyRef.current === key) setQueueBusy(false)
    }
  }

  // Export rendered clip (ED12: never fall back to source media or stale render)
  async function handleExport() {
    if (!latestRenderedPath || hasUnrenderedEdits) {
      setExportResult({ ok: false, text: 'Render first.' })
      return
    }
    setExportResult(null)
    try {
      const saved = await exportClip(latestRenderedPath, edit?.headline?.text || clipTitle || `clip_${clipIndex + 1}`)
      setExportResult({ ok: true, text: `Exported to ${saved}`, path: saved })
    } catch (err) {
      setExportResult({ ok: false, text: err instanceof Error ? err.message : String(err) })
    }
  }

  // Trim controls
  function nudgeBound(edge: 'start' | 'end', delta: number) {
    if (!ctx || !edit) return
    const nextStart =
      edge === 'start'
        ? Number(clamp(edit.start + delta, ctx.window.start, edit.end - MIN_CLIP_SEC).toFixed(2))
        : edit.start
    const nextEnd =
      edge === 'end'
        ? Number(clamp(edit.end + delta, edit.start + MIN_CLIP_SEC, ctx.window.end).toFixed(2))
        : edit.end
    if (nextStart === edit.start && nextEnd === edit.end) return
    commitEdit({ ...edit, start: nextStart, end: nextEnd })
    seekTo(edge === 'start' ? nextStart : nextEnd)
  }

  function toggleCut(index: number) {
    if (!edit) return
    const disabled = edit.disabled_cuts.includes(index)
      ? edit.disabled_cuts.filter((i) => i !== index)
      : [...edit.disabled_cuts, index]
    commitEdit({ ...edit, disabled_cuts: disabled })
  }

  // Headline controls
  function updateHeadline(patch: Partial<HeadlineState>) {
    if (!edit) return
    const current: HeadlineState = edit.headline ?? {
      text: '',
      enabled: false,
      start: 0,
      end: Math.min(3.5, Math.max(1, placeDur))
    }
    const nextHeadline: HeadlineState = { ...current, ...patch }
    // New words or a switch never move the headline of an automatic clip.
    if (!pieces || patch.start !== undefined || patch.end !== undefined) {
      const maxDur = Math.max(1, placeDur)
      const nextStart = clamp(patch.start ?? current.start, 0, maxDur - 0.5)
      const nextEnd = clamp(patch.end ?? current.end, nextStart + 0.5, maxDur)
      nextHeadline.start = Number(nextStart.toFixed(1))
      nextHeadline.end = Number(nextEnd.toFixed(1))
    }
    commitEdit({ ...edit, headline: nextHeadline })
  }

  // Visual overlay actions
  async function handleSuggestVisuals(prefer: 'pexels' | 'gemini') {
    if (!edit) return
    setSuggesting(true)
    const snapshot = structuredClone(edit)
    try {
      await saveClipEdits(jobId, clipIndex, edit)
      const res = await suggestVisuals(jobId, clipIndex, prefer)
      if (res.ok && res.edit) {
        const merged: EditState = { ...res.edit, headline: edit.headline }
        commitEdit(merged, snapshot)
        const newest = merged.overlays[merged.overlays.length - 1]
        if (newest) setSelectedOv(newest.id)
      } else {
        setStatus({ kind: 'failed', detail: res.error || 'No visual suggestions found.' })
      }
    } catch (err) {
      setStatus({ kind: 'failed', detail: err instanceof Error ? err.message : String(err) })
    } finally {
      setSuggesting(false)
    }
  }

  function updateOverlay(id: string, patch: Partial<OverlayItem>) {
    if (!edit) return
    commitEdit({
      ...edit,
      overlays: edit.overlays.map((o) => (o.id === id ? { ...o, ...patch } : o))
    })
  }

  function deleteOverlay(id: string) {
    if (!edit) return
    if (selectedOv === id) setSelectedOv(null)
    commitEdit({ ...edit, overlays: edit.overlays.filter((o) => o.id !== id) })
  }

  // Audio actions
  async function handleSuggestAudio() {
    if (!edit) return
    setSuggestingAudio(true)
    try {
      const res = await suggestAudio(jobId, clipIndex)
      if (res.ok) {
        const kept = edit.audio.filter((a) => !a.suggested)
        commitEdit({ ...edit, audio: [...kept, ...res.audio] })
        reloadLibraryIndex()
      } else {
        setStatus({ kind: 'failed', detail: res.error || 'No audio suggestions found.' })
      }
    } catch (err) {
      setStatus({ kind: 'failed', detail: err instanceof Error ? err.message : String(err) })
    } finally {
      setSuggestingAudio(false)
    }
  }

  function addLibraryItemToClip(lib: LibraryItem, startAt = 0) {
    if (!edit) return
    const clipDur = Math.max(1, placeDur)
    const item: AudioItem = {
      id: `aud_${Date.now().toString(36)}`,
      library_id: lib.id,
      path: lib.path,
      kind: lib.kind,
      start: lib.kind === 'music' ? 0 : clamp(Number(startAt.toFixed(2)), 0, Math.max(0, clipDur - 0.5)),
      duration: lib.kind === 'music' ? Number(clipDur.toFixed(2)) : Math.min(lib.duration, clipDur),
      gain_db: lib.kind === 'music' ? -16 : 0,
      fade_in: lib.kind === 'music' ? 0.5 : 0,
      fade_out: lib.kind === 'music' ? 1.0 : 0,
      loop: lib.kind === 'music',
      duck: lib.kind === 'music',
      suggested: false
    }
    commitEdit({ ...edit, audio: [...edit.audio, item] })
    setSelectedAudio(item.id)
    setLibraryIndex((prev) => ({ ...prev, [lib.id]: lib }))
  }

  function updateAudio(id: string, patch: Partial<AudioItem>) {
    if (!edit) return
    commitEdit({
      ...edit,
      audio: edit.audio.map((a) => (a.id === id ? { ...a, ...patch } : a))
    })
  }

  function deleteAudio(id: string) {
    if (!edit) return
    if (selectedAudio === id) setSelectedAudio(null)
    commitEdit({ ...edit, audio: edit.audio.filter((a) => a.id !== id) })
  }

  // Timeline drag handlers
  const winSpan = ctx ? Math.max(0.1, ctx.window.end - ctx.window.start) : 1
  const pct = (t: number) => (ctx ? ((t - ctx.window.start) / winSpan) * 100 : 0)

  function dragBound(edge: 'start' | 'end', e: React.MouseEvent) {
    e.stopPropagation()
    if (!ctx || !edit || !tlRef.current) return
    const rect = tlRef.current.getBoundingClientRect()
    const beforeDrag = structuredClone(edit)
    let latest = edit
    const move = (ev: MouseEvent) => {
      const t = ctx.window.start + clamp((ev.clientX - rect.left) / rect.width, 0, 1) * winSpan
      latest =
        edge === 'start'
          ? { ...latest, start: Number(clamp(t, ctx.window.start, latest.end - MIN_CLIP_SEC).toFixed(2)) }
          : { ...latest, end: Number(clamp(t, latest.start + MIN_CLIP_SEC, ctx.window.end).toFixed(2)) }
      setEdit(latest)
      seekTo(edge === 'start' ? latest.start : latest.end)
    }
    const up = () => {
      window.removeEventListener('mousemove', move)
      window.removeEventListener('mouseup', up)
      if (latest.start !== beforeDrag.start || latest.end !== beforeDrag.end) {
        commitEdit(latest, beforeDrag)
      }
    }
    window.addEventListener('mousemove', move)
    window.addEventListener('mouseup', up)
  }

  function dragOverlayOnStage(item: OverlayItem, e: React.MouseEvent) {
    e.stopPropagation()
    if (!edit || !stageRef.current) return
    setSelectedOv(item.id)
    const rect = stageRef.current.getBoundingClientRect()
    const ox = e.clientX
    const oy = e.clientY
    const origX = item.x
    const origY = item.y
    const beforeDrag = structuredClone(edit)
    let latest = edit
    const move = (ev: MouseEvent) => {
      const nx = clamp(origX + (ev.clientX - ox) / rect.width, 0.12, 0.88)
      const ny = clamp(origY + (ev.clientY - oy) / rect.height, 0.03, 0.72)
      latest = {
        ...latest,
        overlays: latest.overlays.map((o) => (o.id === item.id ? { ...o, x: nx, y: ny } : o))
      }
      setEdit(latest)
    }
    const up = () => {
      window.removeEventListener('mousemove', move)
      window.removeEventListener('mouseup', up)
      commitEdit(latest, beforeDrag)
    }
    window.addEventListener('mousemove', move)
    window.addEventListener('mouseup', up)
  }

  function dragOverlayBar(item: OverlayItem, mode: 'move' | 'left' | 'right', e: React.MouseEvent) {
    e.stopPropagation()
    if (!edit || !ovRailRef.current) return
    setSelectedOv(item.id)
    const rect = ovRailRef.current.getBoundingClientRect()
    const clipDur = Math.max(0.5, placeDur)
    const startX = e.clientX
    const s0 = item.start
    const e0 = item.end
    const beforeDrag = structuredClone(edit)
    let latest = edit
    const move = (ev: MouseEvent) => {
      const dt = ((ev.clientX - startX) / rect.width) * clipDur
      let ns = s0
      let ne = e0
      if (mode === 'move') {
        ns = clamp(s0 + dt, 0, Math.max(0, clipDur - (e0 - s0)))
        ne = ns + (e0 - s0)
      } else if (mode === 'left') {
        ns = clamp(s0 + dt, 0, e0 - 0.5)
      } else {
        ne = clamp(e0 + dt, s0 + 0.5, clipDur)
      }
      latest = {
        ...latest,
        overlays: latest.overlays.map((o) =>
          o.id === item.id ? { ...o, start: Number(ns.toFixed(2)), end: Number(ne.toFixed(2)) } : o
        )
      }
      setEdit(latest)
    }
    const up = () => {
      window.removeEventListener('mousemove', move)
      window.removeEventListener('mouseup', up)
      commitEdit(latest, beforeDrag)
    }
    window.addEventListener('mousemove', move)
    window.addEventListener('mouseup', up)
  }

  function dragAudioBar(item: AudioItem, mode: 'move' | 'left' | 'right', e: React.MouseEvent) {
    e.stopPropagation()
    if (!edit || !audRailRef.current) return
    setSelectedAudio(item.id)
    const rect = audRailRef.current.getBoundingClientRect()
    const clipDur = Math.max(0.5, placeDur)
    const startX = e.clientX
    const s0 = item.start
    const d0 = item.duration ?? clipDur
    const beforeDrag = structuredClone(edit)
    let latest = edit
    const move = (ev: MouseEvent) => {
      const dt = ((ev.clientX - startX) / rect.width) * clipDur
      let ns = s0
      let nd = d0
      if (mode === 'move') {
        ns = clamp(s0 + dt, 0, Math.max(0, clipDur - 0.3))
      } else if (mode === 'left') {
        ns = clamp(s0 + dt, 0, s0 + d0 - 0.3)
        nd = d0 - (ns - s0)
      } else {
        nd = clamp(d0 + dt, 0.3, clipDur - s0)
      }
      latest = {
        ...latest,
        audio: latest.audio.map((a) =>
          a.id === item.id ? { ...a, start: Number(ns.toFixed(2)), duration: Number(nd.toFixed(2)) } : a
        )
      }
      setEdit(latest)
    }
    const up = () => {
      window.removeEventListener('mousemove', move)
      window.removeEventListener('mouseup', up)
      commitEdit(latest, beforeDrag)
    }
    window.addEventListener('mousemove', move)
    window.addEventListener('mouseup', up)
  }

  function handleAudioRailDrop(e: DragEvent<HTMLDivElement>) {
    e.preventDefault()
    if (!edit || !audRailRef.current) return
    const raw = e.dataTransfer.getData('application/x-publikclip-audio')
    if (!raw) return
    const lib = JSON.parse(raw) as LibraryItem
    const rect = audRailRef.current.getBoundingClientRect()
    const clipDur = Math.max(0.5, placeDur)
    const dropAt = clamp((e.clientX - rect.left) / rect.width, 0, 1) * clipDur
    addLibraryItemToClip(lib, dropAt)
  }

  // Live caption chunk at current playhead (mirrors captions/ass.py preset look)
  const presetId = edit?.caption_preset ?? ctx?.run_caption_preset
  const activePreset =
    ctx?.automatic_ranges && !isSupportedCaptionPreset(presetId) ? HOUSE_CAPTIONS : resolveCaptionPreset(presetId)
  const clipWords = useMemo(() => {
    if (!ctx || !edit) return []
    if (pieces) {
      return pieces.flatMap((p) => ctx.words.filter((w) => (w.start + w.end) / 2 >= p.start && (w.start + w.end) / 2 < p.end))
    }
    return ctx.words.filter((w) => w.end > edit.start && w.start < edit.end)
  }, [ctx, edit, pieces])

  const liveCaptionWords = useMemo(() => {
    if (!clipWords.length) return { words: [], activeIdx: -1 }
    const idx = clipWords.findIndex((w) => playhead >= w.start && playhead <= w.end + 0.12)
    const anchor = idx >= 0 ? idx : Math.max(0, clipWords.findIndex((w) => w.start >= playhead))
    const maxW = activePreset.maxWords
    const chunkStart = Math.floor(Math.max(0, anchor) / maxW) * maxW
    const slice = clipWords.slice(chunkStart, chunkStart + maxW)
    return { words: slice, activeIdx: idx >= 0 ? idx - chunkStart : 0 }
  }, [activePreset.maxWords, clipWords, playhead])

  // Waveform path
  const wavePath = useMemo(() => {
    if (!ctx?.rms.length) return ''
    const n = ctx.rms.length
    const top = ctx.rms.map((r, i) => `${(i / Math.max(1, n - 1)) * 1000},${50 - r * 44}`)
    const bot = ctx.rms
      .slice()
      .reverse()
      .map((r, i) => `${((n - 1 - i) / Math.max(1, n - 1)) * 1000},${50 + r * 44}`)
    return `M ${top.join(' L ')} L ${bot.join(' L ')} Z`
  }, [ctx?.rms])

  const needsRender = Boolean(edit) && (!latestRenderedPath || hasUnrenderedEdits)
  const canExport = Boolean(latestRenderedPath) && !hasUnrenderedEdits && status.kind !== 'rendering' && status.kind !== 'saving'
  const stateLabel =
    status.kind === 'rendering'
      ? 'Rendering'
      : status.kind === 'saving'
        ? 'Saving'
        : status.kind === 'failed'
          ? 'Failed'
          : needsRender
            ? 'Render first'
            : status.kind === 'saved'
              ? 'Saved'
              : 'Ready'

  if (!ctx || !edit) {
    return (
      <div className="ed-view">
        <header className="ed-topbar">
          <button type="button" className="ed-btn ed-btn-sm" onClick={onClose}>
            &larr; Back
          </button>
          {topBarLeft}
          <div className="ed-topbar-right">
            {topBarExtra}
            <span className={`ed-state ed-state-${status.kind}`}>{stateLabel}</span>
          </div>
        </header>
        {belowTopBar}
        {status.kind === 'failed' ? (
          <div className="ed-feedback-bar ed-feedback-err" role="alert">
            <span>{status.detail}</span>
          </div>
        ) : (
          <div className="editor-loading">Loading clip editor...</div>
        )}
      </div>
    )
  }

  const relPlayhead = pieces ? toOutputTime(pieces, playhead, pieceRef.current) : playhead - edit.start
  const clipDur = Math.max(0.5, placeDur)
  const headline = edit.headline ?? { text: '', enabled: false, start: 0, end: Math.min(3.5, clipDur) }
  const headlineLook = ctx.automatic_headline ?? null
  const headlineLayout = layoutHeadline(headline.text)
  const label = headlineLook && headline.text.trim() ? layoutLabel(headline.text, headlineLook) : null
  const showHeadlineNow =
    previewMode === 'source' &&
    headline.enabled &&
    headline.text.trim().length > 0 &&
    relPlayhead >= headline.start &&
    relPlayhead <= headline.end
  const visibleOverlays =
    previewMode === 'source'
      ? edit.overlays.filter((o) => relPlayhead >= o.start && relPlayhead <= o.end)
      : []
  const activeAudio = edit.audio.find((a) => a.id === selectedAudio) ?? null
  const renderedUrl = latestRenderedPath ? `${mediaUrl(latestRenderedPath)}${latestRenderedPath.includes('?') ? '&' : '?'}v=${renderRev}` : ''

  return (
    <div className="ed-view">
      <header className="ed-topbar">
        <div className="ed-topbar-left">
          <button type="button" className="ed-btn ed-btn-sm" onClick={onClose}>
            &larr; Back
          </button>
          {topBarLeft ?? (
            <span className="ed-clip-counter">
              Clip {clipNumber ?? clipIndex + 1}
              {clipCount ? ` of ${clipCount}` : ''}
            </span>
          )}
          <span
            className={`ed-state ed-state-${status.kind}`}
            data-editor-state={status.kind}
            role="status"
          >
            {stateLabel}
          </span>
        </div>

        <div className="ed-topbar-right">
          <div className="ed-icon-group">
            <button
              type="button"
              className="ed-btn ed-btn-sm ed-btn-icon"
              disabled={past.length === 0 || status.kind === 'rendering'}
              onClick={handleUndo}
              aria-label={past.length > 0 ? `Undo (${past.length})` : 'Undo'}
              title={past.length > 0 ? `Undo (${past.length})` : 'Undo'}
            >
              <Icon name="undo" />
              <span className="ed-sr-only">Undo</span>
            </button>
            <button
              type="button"
              className="ed-btn ed-btn-sm ed-btn-icon"
              disabled={future.length === 0 || status.kind === 'rendering'}
              onClick={handleRedo}
              aria-label="Redo"
              title="Redo"
            >
              <EdIcon name="redo" />
              <span className="ed-sr-only">Redo</span>
            </button>
          </div>

          {topBarExtra}

          {(effectiveClipId || accounts.length > 0) && (() => {
            const activeAcct = accounts.find((a) => a.id === queueAccount) ?? accounts[0] ?? null
            const activeName = activeAcct ? activeAcct.handle || activeAcct.id : null
            const needsBotSync = Boolean(effectiveClipId && hasSavedEdit)
            const botSyncCurrent =
              !needsBotSync ||
              (botSync.state === 'ok' && botSync.clipId === effectiveClipId && Boolean(currentEditHash) && botSync.editHash === currentEditHash)
            const canQueue = canExport && botSyncCurrent
            const queueTitle = !canExport
              ? 'Render first'
              : !botSyncCurrent
                ? (botSync.reason || 'Updating bot clip...')
                : undefined
            return (
              <div ref={queueMenuRef} className="ed-queue-split">
                <button
                  type="button"
                  className="ed-btn ed-btn-sm ed-queue-action"
                  disabled={!activeAcct || !canQueue || queueBusy}
                  title={queueTitle}
                  onClick={() => void (effectiveClipId ? handleQueueFor() : handleSendToBot())}
                >
                  {activeAcct && <Icon name={platformIcon(activeAcct.platform)} />}
                  <span>
                    {queueBusy
                      ? 'Queueing...'
                      : botSync.state === 'syncing'
                        ? 'Updating bot...'
                        : activeName
                          ? effectiveClipId
                            ? `Queue for ${activeName}`
                            : `Send to ${activeName}`
                          : 'No connected accounts'}
                  </span>
                </button>
                {accounts.length > 1 && (
                  <button
                    type="button"
                    className="ed-btn ed-btn-sm ed-queue-caret"
                    aria-label="Choose account"
                    aria-haspopup="listbox"
                    aria-expanded={accountMenuOpen}
                    disabled={!canQueue || queueBusy}
                    title={queueTitle}
                    onClick={() => setAccountMenuOpen((o) => !o)}
                  >
                    <EdIcon name="chevron" />
                  </button>
                )}
                {accountMenuOpen && accounts.length > 1 && (
                  <div className="ed-queue-menu" role="listbox" aria-label="Accounts">
                    {accounts.map((a) => {
                      const selected = a.id === activeAcct?.id
                      return (
                        <button
                          key={a.id}
                          type="button"
                          role="option"
                          aria-selected={selected}
                          className={`ed-queue-option ${selected ? 'ed-queue-option-on' : ''}`}
                          onClick={() => {
                            setQueueAccount(a.id)
                            setAccountMenuOpen(false)
                          }}
                        >
                          <Icon name={platformIcon(a.platform)} />
                          <span>{a.handle || a.id}</span>
                        </button>
                      )
                    })}
                  </div>
                )}
              </div>
            )
          })()}

          <button
            type="button"
            className="ed-btn ed-btn-sm"
            disabled={!canExport}
            title={!canExport ? 'Render first' : 'Save to Downloads'}
            onClick={() => void handleExport()}
          >
            Export
          </button>

          <button
            type="button"
            className="ed-btn ed-btn-primary ed-btn-sm"
            disabled={status.kind === 'rendering'}
            onClick={() => void handleRender()}
          >
            {status.kind === 'rendering' ? 'Rendering...' : 'Render'}
          </button>
        </div>
      </header>

      <div className="ed-below-bar">
        {belowTopBar}
        {(status.kind === 'failed' ||
          status.kind === 'rendering' ||
          botSync.state === 'syncing' ||
          botSync.state === 'error' ||
          queueResult ||
          exportResult) && (
          <div className="ed-feedback-bar" role="status">
            {status.kind === 'rendering' && (
              <span className="ed-feedback-info">{status.detail}</span>
            )}
            {status.kind === 'failed' && (
              <span className="ed-feedback-err" role="alert">
                Failed: {status.detail}
              </span>
            )}
            {botSync.state === 'syncing' && (
              <span className="ed-feedback-info">{botSync.reason}</span>
            )}
            {botSync.state === 'error' && (
              <span className="ed-feedback-err" role="alert" data-use-edit-error>
                Bot rejected edit: {botSync.reason}
              </span>
            )}
            {queueResult && (
              <span className={queueResult.ok ? 'ed-feedback-ok' : 'ed-feedback-err'}>
                {queueResult.text}
              </span>
            )}
            {exportResult && (
              <span className={exportResult.ok ? 'ed-feedback-ok' : 'ed-feedback-err'}>
                {exportResult.text}{' '}
                {exportResult.ok && exportResult.path && isTauriRuntime() && (
                  <button
                    type="button"
                    className="ed-btn ed-btn-sm"
                    onClick={() => void revealItemInDir(exportResult.path!).catch(() => {})}
                  >
                    Show in folder
                  </button>
                )}
              </span>
            )}
          </div>
        )}
      </div>

      <div className="ed-workspace">
        {/* Left: Large 9:16 preview */}
        <section className="ed-preview-col" aria-label="9:16 preview">
          <div ref={stageRef} className="ed-stage-frame" onClick={togglePlay}>
            <video
              ref={videoRef}
              key={previewMode === 'rendered' ? renderedUrl : ctx.media_path}
              className={previewMode === 'rendered' ? 'ed-stage-video-fit' : 'ed-stage-video'}
              src={previewMode === 'rendered' ? renderedUrl : mediaUrl(ctx.media_path)}
              playsInline
              preload="auto"
              onLoadedMetadata={(e) => {
                const v = e.currentTarget
                if (previewMode === 'source') v.currentTime = pieces ? toSourceTime(pieces, relPlayhead) : edit.start
                updateCropTransform(playhead)
              }}
              onEnded={() => setPlaying(false)}
            />

            {showHeadlineNow && label && (() => {
              const scale = stageSize.w > 0 ? stageSize.w / HEADLINE_PLAY_RES_X : 0.3
              const px = (n: number) => `${(n * scale).toFixed(2)}px`
              return (
                <div
                  className="ed-stage-label"
                  data-preview-headline
                  data-headline-lines={label.lines.length}
                  style={{ top: `${(label.centerY / 1920) * 100}%`, fontSize: px(label.em), lineHeight: px(label.lineHeight) }}
                >
                  {label.lines.map((line, i) => (
                    <span key={i} style={{ padding: `0 ${px(label.pad)}`, borderRadius: px(label.em * 0.26) }}>
                      {line}
                      {i === label.lines.length - 1 &&
                        label.emoji.map((file, k) => (
                          <img
                            key={k}
                            src={mediaUrl(file)}
                            alt=""
                            style={{
                              width: px(label.emojiSize),
                              height: px(label.emojiSize),
                              marginLeft: px(k ? label.emojiNext : label.emojiGap)
                            }}
                          />
                        ))}
                    </span>
                  ))}
                </div>
              )
            })()}

            {showHeadlineNow && !label && headlineLayout.lines.length > 0 && (() => {
              const hlScale = stageSize.w > 0 ? stageSize.w / HEADLINE_PLAY_RES_X : 0.3
              return (
                <div
                  className="ed-stage-headline"
                  data-preview-headline
                  data-headline-size={headlineLayout.fontSize}
                  data-headline-lines={headlineLayout.lines.length}
                  data-headline-truncated={headlineLayout.truncated ? 'true' : 'false'}
                  style={{
                    top: `${HEADLINE_CENTER_Y_PCT}%`,
                    maxWidth: `${HEADLINE_MAX_WIDTH_PCT}%`,
                    fontSize: `${(headlineLayout.fontSize * HEADLINE_CSS_FONT_RATIO * hlScale).toFixed(2)}px`,
                    padding: `${(HEADLINE_BOX_PAD * 0.65 * hlScale).toFixed(1)}px ${(HEADLINE_BOX_PAD * hlScale).toFixed(1)}px`
                  }}
                >
                  {headlineLayout.lines.join('\n')}
                </div>
              )
            })()}

            {visibleOverlays.map((o) => (
              <img
                key={o.id}
                src={mediaUrl(o.image_path)}
                alt={o.query}
                className={`ed-stage-ov ${selectedOv === o.id ? 'ed-stage-ov-sel' : ''}`}
                style={{
                  left: `${o.x * 100}%`,
                  top: `${o.y * 100}%`,
                  width: `${o.scale * 100}%`,
                  transform: 'translate(-50%, 0)'
                }}
                draggable={false}
                onMouseDown={(e) => dragOverlayOnStage(o, e)}
              />
            ))}

            {previewMode === 'source' && liveCaptionWords.words.length > 0 && (
              <div
                className="ed-stage-caption"
                data-preview-caption={activePreset.id}
                style={{
                  fontFamily: activePreset.fontFamily,
                  textTransform: activePreset.uppercase ? 'uppercase' : 'none'
                }}
              >
                {liveCaptionWords.words.map((w, idx) => (
                  <span
                    key={`${w.start}-${idx}`}
                    className="ed-stage-caption-word"
                    style={{
                      color:
                        idx === liveCaptionWords.activeIdx
                          ? activePreset.activeColor
                          : activePreset.primaryColor
                    }}
                  >
                    {w.word}
                  </span>
                ))}
              </div>
            )}
          </div>

          <div className="ed-transport">
            <button
              type="button"
              className="ed-play-btn"
              onClick={togglePlay}
              aria-label={playing ? 'Pause' : 'Play'}
            >
              <EdIcon name={playing ? 'pause' : 'play'} />
            </button>
            <span className="ed-time-readout">
              {fmt(Math.max(0, relPlayhead))} / {fmt(outputDuration)}
            </span>
            {latestRenderedPath && (
              <div className="ed-mode-toggle">
                <button
                  type="button"
                  className={`ed-chip ${previewMode === 'source' ? 'ed-chip-on' : ''}`}
                  style={{ height: 26, padding: '0 7px' }}
                  onClick={() => {
                    setPlaying(false)
                    setPreviewMode('source')
                  }}
                >
                  Preview
                </button>
                <button
                  type="button"
                  className={`ed-chip ${previewMode === 'rendered' ? 'ed-chip-on' : ''}`}
                  style={{ height: 26, padding: '0 7px' }}
                  onClick={() => {
                    setPlaying(false)
                    setPreviewMode('rendered')
                  }}
                >
                  Rendered
                </button>
              </div>
            )}
          </div>
        </section>

        {/* Right: Single panel with 5 simple tabs */}
        <section className="ed-panel-col" aria-label="Editor controls">
          <div className="ed-tabs" role="tablist" aria-label="Editor sections">
            {[...TABS, ...(effectiveClipId ? [{ id: 'post' as EditorTab, label: 'Post' }] : [])].map((t) => (
              <button
                key={t.id}
                type="button"
                role="tab"
                aria-selected={tab === t.id}
                className={`ed-tab ${tab === t.id ? 'ed-tab-on' : ''}`}
                onClick={() => setTab(t.id)}
              >
                {t.label}
              </button>
            ))}
          </div>

          <div className="ed-tab-body" role="tabpanel">
            {tab === 'captions' && (
              <>
                <div className="ed-field">
                  <h2 className="ed-heading">Caption style</h2>
                  <div className="ed-preset-grid">
                    {ctx.automatic_ranges && !isSupportedCaptionPreset(ctx.run_caption_preset) && (
                      <button
                        type="button"
                        aria-pressed={!edit.caption_preset}
                        className={`ed-preset-btn ${edit.caption_preset ? '' : 'ed-preset-on'}`}
                        onClick={() => commitEdit({ ...edit, caption_preset: null })}
                      >
                        <span className="ed-preset-swatch" aria-hidden="true" style={{
                            fontFamily: HOUSE_CAPTIONS.fontFamily,
                            fontSize: HOUSE_CAPTIONS.sampleSize,
                            textTransform: 'uppercase',
                            textShadow: '0 2px 0 #000, -1px -1px 0 #000, 1px -1px 0 #000, -1px 1px 0 #000, 1px 1px 0 #000'
                          }}>
                          Watch this
                        </span>
                        <span className="ed-preset-name">Original</span>
                      </button>
                    )}
                    {ENGINE_CAPTION_PRESETS.map((preset) => {
                      const active = activePreset.id === preset.id
                      const strokeShadow =
                        preset.outlinePx >= 3
                          ? '0 2px 0 #000, -1px -1px 0 #000, 1px -1px 0 #000, -1px 1px 0 #000, 1px 1px 0 #000'
                          : preset.outlinePx === 2
                            ? '0 1px 0 #000, -1px 0 0 #000, 1px 0 0 #000, 0 -1px 0 #000'
                            : '0 1px 2px rgba(0,0,0,0.85)'
                      return (
                        <button
                          key={preset.id}
                          type="button"
                          data-caption-preset={preset.id}
                          aria-pressed={active}
                          className={`ed-preset-btn ${active ? 'ed-preset-on' : ''}`}
                          onClick={() => commitEdit({ ...edit, caption_preset: preset.id })}
                        >
                          <span
                            className="ed-preset-swatch"
                            aria-hidden="true"
                            style={{
                              fontFamily: preset.fontFamily,
                              fontWeight: preset.fontWeight,
                              fontSize: preset.sampleSize,
                              textTransform: preset.uppercase ? 'uppercase' : 'none',
                              textShadow: strokeShadow,
                              transform: preset.condensed ? 'scaleY(1.12)' : undefined
                            }}
                          >
                            <span style={{ color: preset.primaryColor }}>Watch</span>{' '}
                            <span style={{ color: preset.activeColor }}>this</span>
                          </span>
                          <span className="ed-preset-name">{preset.label}</span>
                        </button>
                      )
                    })}
                  </div>
                </div>

                {clipWords.length > 0 && (
                  <div className="ed-field">
                    <h2 className="ed-heading">Transcript</h2>
                    <p className="ed-transcript">
                      {clipWords.map((w, i) => {
                        const isCurrent =
                          playhead >= w.start - 0.02 &&
                          (playhead <= w.end + 0.02 ||
                            (i < clipWords.length - 1 && playhead < clipWords[i + 1].start))
                        return (
                          <span key={`${w.start}-${i}`}>
                            <button
                              type="button"
                              className={`ed-word ${isCurrent ? 'ed-word-now' : ''}`}
                              onClick={() => seekTo(w.start)}
                            >
                              {w.word}
                            </button>
                            {i < clipWords.length - 1 ? ' ' : ''}
                          </span>
                        )
                      })}
                    </p>
                  </div>
                )}
              </>
            )}

            {tab === 'headline' && (
              <>
                <div className="ed-field">
                  <div className="ed-row" style={{ justifyContent: 'space-between' }}>
                    <h2 className="ed-heading">Opening headline</h2>
                    <label className="ed-row" style={{ fontSize: 12, cursor: 'pointer' }}>
                      <input
                        type="checkbox"
                        checked={headline.enabled}
                        onChange={(e) => updateHeadline({ enabled: e.target.checked })}
                      />
                      Show on preview
                    </label>
                  </div>
                  <input
                    type="text"
                    className="ed-input"
                    placeholder="Short hook headline..."
                    value={headline.text}
                    onChange={(e) => updateHeadline({ text: e.target.value })}
                  />
                  {!headlineLook && headlineLayout.truncated && (
                    <span
                      className="ed-feedback-info"
                      style={{ fontSize: 12 }}
                      role="status"
                      data-headline-truncated-notice
                    >
                      Cut at 3 lines (56 px) with &quot;...&quot;.
                    </span>
                  )}
                  <div className="ed-row">
                    <label className="ed-row" style={{ fontSize: 12 }}>
                      <span className="ed-label">Start (s)</span>
                      <input
                        type="number"
                        step="0.5"
                        min="0"
                        max={clipDur}
                        className="ed-input"
                        style={{ width: 78, height: 30 }}
                        value={Number(headline.start.toFixed(1))}
                        onChange={(e) => updateHeadline({ start: Number(e.target.value) || 0 })}
                      />
                    </label>
                    <label className="ed-row" style={{ fontSize: 12 }}>
                      <span className="ed-label">End (s)</span>
                      <input
                        type="number"
                        step="0.5"
                        min="0.5"
                        max={clipDur}
                        className="ed-input"
                        style={{ width: 78, height: 30 }}
                        value={Number(headline.end.toFixed(1))}
                        onChange={(e) => updateHeadline({ end: Number(e.target.value) || 3 })}
                      />
                    </label>
                  </div>
                </div>

                <div className="ed-field" style={{ paddingTop: 10, borderTop: '1px solid var(--line)' }}>
                  <div className="ed-row" style={{ justifyContent: 'space-between' }}>
                    <h2 className="ed-heading">Visual overlays ({edit.overlays.length})</h2>
                    <div className="ed-row">
                      <button
                        type="button"
                        className="ed-btn ed-btn-sm"
                        disabled={suggesting}
                        onClick={() => void handleSuggestVisuals('pexels')}
                      >
                        {suggesting ? 'Searching...' : '+ Stock'}
                      </button>
                      <button
                        type="button"
                        className="ed-btn ed-btn-sm"
                        disabled={suggesting}
                        onClick={() => void handleSuggestVisuals('gemini')}
                      >
                        + AI card
                      </button>
                    </div>
                  </div>

                  {edit.overlays.length === 0 ? (
                    <p style={{ fontSize: 12, color: 'var(--dim)' }}>
                      No overlays yet. Add stock or AI visuals above.
                    </p>
                  ) : (
                    <div className="ed-list">
                      {edit.overlays.map((o) => (
                        <div
                          key={o.id}
                          className={`ed-list-row ${selectedOv === o.id ? 'ed-list-row-active' : ''}`}
                          onClick={() => setSelectedOv(o.id)}
                        >
                          <span style={{ fontSize: 13 }}>{o.query || o.phrase || 'Overlay'}</span>
                          <div className="ed-row">
                            {ENGINE_OVERLAY_ANIMS.map((anim) => (
                              <button
                                key={anim}
                                type="button"
                                className={`ed-chip ${o.animation === anim ? 'ed-chip-on' : ''}`}
                                style={{ height: 24, padding: '0 7px' }}
                                onClick={(e) => {
                                  e.stopPropagation()
                                  updateOverlay(o.id, { animation: anim })
                                }}
                              >
                                {anim}
                              </button>
                            ))}
                            <button
                              type="button"
                              className="ed-btn ed-btn-sm"
                              onClick={(e) => {
                                e.stopPropagation()
                                updateOverlay(o.id, { scale: clamp(o.scale - 0.08, 0.15, 0.85) })
                              }}
                              aria-label="Shrink overlay"
                            >
                              -
                            </button>
                            <span className="ed-num" style={{ fontSize: 12 }}>
                              {Math.round(o.scale * 100)}%
                            </span>
                            <button
                              type="button"
                              className="ed-btn ed-btn-sm"
                              onClick={(e) => {
                                e.stopPropagation()
                                updateOverlay(o.id, { scale: clamp(o.scale + 0.08, 0.15, 0.85) })
                              }}
                              aria-label="Grow overlay"
                            >
                              +
                            </button>
                            <button
                              type="button"
                              className="ed-btn ed-btn-sm ed-btn-danger"
                              onClick={(e) => {
                                e.stopPropagation()
                                deleteOverlay(o.id)
                              }}
                            >
                              Remove
                            </button>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </>
            )}

            {tab === 'sound' && (
              <>
                <div className="ed-row" style={{ justifyContent: 'space-between' }}>
                  <h2 className="ed-heading">Audio tracks ({edit.audio.length})</h2>
                  <div className="ed-row">
                    <button
                      type="button"
                      className="ed-btn ed-btn-sm"
                      disabled={suggestingAudio}
                      onClick={() => void handleSuggestAudio()}
                    >
                      {suggestingAudio ? 'Finding...' : 'Suggest sound'}
                    </button>
                    <button
                      type="button"
                      className={`ed-btn ed-btn-sm ${showAudioLib ? 'ed-btn-primary' : ''}`}
                      onClick={() => setShowAudioLib((s) => !s)}
                    >
                      {showAudioLib ? 'Hide library' : 'Library'}
                    </button>
                  </div>
                </div>

                {edit.audio.length === 0 ? (
                  <p style={{ fontSize: 12, color: 'var(--dim)' }}>
                    No music or SFX added. Open Library or click Suggest sound.
                  </p>
                ) : (
                  <div className="ed-list">
                    {edit.audio.map((a) => {
                      const lib = libraryIndex[a.library_id]
                      return (
                        <div
                          key={a.id}
                          className={`ed-list-row ${selectedAudio === a.id ? 'ed-list-row-active' : ''}`}
                          onClick={() => setSelectedAudio(a.id)}
                          style={{ cursor: 'pointer' }}
                        >
                          <div>
                            <div style={{ fontSize: 13 }}>
                              {soundName(a.library_id, lib)}
                              {a.suggested ? ' (suggested)' : ''}
                            </div>
                            <div className="ed-num" style={{ fontSize: 12, color: 'var(--dim)' }}>
                              {a.kind} · <span className="ed-time">{fmt(a.start)}</span> · {a.gain_db} dB
                            </div>
                          </div>
                          <div className="ed-row">
                            {a.suggested && (
                              <button
                                type="button"
                                className="ed-btn ed-btn-sm"
                                onClick={(e) => {
                                  e.stopPropagation()
                                  updateAudio(a.id, { suggested: false })
                                }}
                              >
                                Keep
                              </button>
                            )}
                            <button
                              type="button"
                              className="ed-btn ed-btn-sm ed-btn-danger"
                              onClick={(e) => {
                                e.stopPropagation()
                                deleteAudio(a.id)
                              }}
                            >
                              Remove
                            </button>
                          </div>
                        </div>
                      )
                    })}
                  </div>
                )}

                {activeAudio && (
                  <div className="ed-field" style={{ paddingTop: 10, borderTop: '1px solid var(--line)' }}>
                    <span className="ed-label">
                      Track settings: {soundName(activeAudio.library_id, libraryIndex[activeAudio.library_id])}
                    </span>
                    <label className="ed-slider-row">
                      <span>Gain</span>
                      <input
                        type="range"
                        min={-30}
                        max={6}
                        step={1}
                        value={activeAudio.gain_db}
                        onChange={(e) => updateAudio(activeAudio.id, { gain_db: Number(e.target.value) })}
                      />
                      <span className="ed-num">{activeAudio.gain_db} dB</span>
                    </label>
                    <label className="ed-slider-row">
                      <span>Fade in</span>
                      <input
                        type="range"
                        min={0}
                        max={4}
                        step={0.1}
                        value={activeAudio.fade_in}
                        onChange={(e) => updateAudio(activeAudio.id, { fade_in: Number(e.target.value) })}
                      />
                      <span className="ed-num">{activeAudio.fade_in.toFixed(1)}s</span>
                    </label>
                    <label className="ed-slider-row">
                      <span>Fade out</span>
                      <input
                        type="range"
                        min={0}
                        max={4}
                        step={0.1}
                        value={activeAudio.fade_out}
                        onChange={(e) => updateAudio(activeAudio.id, { fade_out: Number(e.target.value) })}
                      />
                      <span className="ed-num">{activeAudio.fade_out.toFixed(1)}s</span>
                    </label>
                    <div className="ed-row">
                      <label className="ed-row" style={{ fontSize: 12, cursor: 'pointer' }}>
                        <input
                          type="checkbox"
                          checked={activeAudio.loop}
                          onChange={(e) => updateAudio(activeAudio.id, { loop: e.target.checked })}
                        />
                        Loop
                      </label>
                      <label className="ed-row" style={{ fontSize: 12, cursor: 'pointer' }}>
                        <input
                          type="checkbox"
                          checked={activeAudio.duck}
                          onChange={(e) => updateAudio(activeAudio.id, { duck: e.target.checked })}
                        />
                        Duck under speech
                      </label>
                    </div>
                  </div>
                )}
              </>
            )}

            {tab === 'crop' && (
              <>
                <div className="ed-field">
                  <h2 className="ed-heading">Camera framing</h2>
                  <div className="ed-preset-grid">
                    {ENGINE_CAMERA_MODES.map((m) => {
                      const active = (edit.camera_mode ?? ctx.run_camera_mode ?? 'cut') === m.id
                      return (
                        <button
                          key={m.id}
                          type="button"
                          data-camera-mode={m.id}
                          aria-pressed={active}
                          className={`ed-preset-btn ${active ? 'ed-preset-on' : ''}`}
                          onClick={() => commitEdit({ ...edit, camera_mode: m.id })}
                        >
                          <span style={{ fontSize: 13, fontWeight: 700 }}>{m.label}</span>
                          <span className="ed-preset-meta">{m.note}</span>
                        </button>
                      )
                    })}
                  </div>
                </div>

                <div className="ed-kv-grid">
                  <div className="ed-kv">
                    <span className="ed-label">Source</span>
                    <strong>
                      {ctx.probe.width}x{ctx.probe.height}
                    </strong>
                  </div>
                  <div className="ed-kv">
                    <span className="ed-label">Crop window</span>
                    <strong>
                      {cropBox ? `${cropBox[2]}x${cropBox[3]}` : '9:16'}
                    </strong>
                  </div>
                  <div className="ed-kv">
                    <span className="ed-label">Origin (x, y)</span>
                    <strong>
                      {cropBox ? `${cropBox[0]}, ${cropBox[1]}` : 'center'}
                    </strong>
                  </div>
                </div>
              </>
            )}

            {tab === 'trim' && (
              <>
                <div className="ed-kv-grid">
                  <div className="ed-kv">
                    <span className="ed-label">Start</span>
                    <strong data-trim-start>{fmt(edit.start)}</strong>
                  </div>
                  <div className="ed-kv">
                    <span className="ed-label">End</span>
                    <strong data-trim-end>{fmt(edit.end)}</strong>
                  </div>
                  <div className="ed-kv">
                    <span className="ed-label">Output</span>
                    <strong data-trim-output>{outputDuration.toFixed(1)}s</strong>
                  </div>
                </div>

                <div className="ed-row" style={{ justifyContent: 'space-between' }}>
                  <div className="ed-row">
                    <span className="ed-label">In</span>
                    <button
                      type="button"
                      className="ed-btn ed-btn-sm"
                      onClick={() => nudgeBound('start', -0.5)}
                    >
                      -0.5s
                    </button>
                    <button
                      type="button"
                      className="ed-btn ed-btn-sm"
                      onClick={() => nudgeBound('start', 0.5)}
                    >
                      +0.5s
                    </button>
                  </div>
                  <div className="ed-row">
                    <span className="ed-label">Out</span>
                    <button
                      type="button"
                      className="ed-btn ed-btn-sm"
                      onClick={() => nudgeBound('end', -0.5)}
                    >
                      -0.5s
                    </button>
                    <button
                      type="button"
                      className="ed-btn ed-btn-sm"
                      onClick={() => nudgeBound('end', 0.5)}
                    >
                      +0.5s
                    </button>
                  </div>
                </div>

                <div className="ed-field" style={{ paddingTop: 10, borderTop: '1px solid var(--line)' }}>
                  <label className="ed-row" style={{ fontSize: 13, cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={edit.remove_dead_space}
                      onChange={(e) => commitEdit({ ...edit, remove_dead_space: e.target.checked })}
                    />
                    Remove dead space ({ctx.auto_cuts.length} detected)
                  </label>

                  {edit.remove_dead_space && ctx.auto_cuts.length > 0 && (
                    <div className="ed-list">
                      {ctx.auto_cuts.map((c, idx) => {
                        const kept = edit.disabled_cuts.includes(idx)
                        return (
                          <div key={`${c.start}-${idx}`} className="ed-list-row">
                            <span className="ed-num" style={{ fontSize: 13 }}>
                              {fmt(c.start)} to {fmt(c.end)} ({c.reason})
                            </span>
                            <button
                              type="button"
                              className={`ed-chip ${kept ? '' : 'ed-chip-on'}`}
                              style={{ height: 24 }}
                              onClick={() => toggleCut(idx)}
                            >
                              {kept ? 'Keeping' : 'Cutting'}
                            </button>
                          </div>
                        )
                      })}
                    </div>
                  )}
                </div>
              </>
            )}

            {effectiveClipId && (tab === 'post' || visitedPost === effectiveClipId) && (
              <div hidden={tab !== 'post'}>
                <ClipCaptionAndPostPanel
                  key={effectiveClipId}
                  clipId={effectiveClipId}
                  accounts={accounts.map((a) => ({ id: a.id, label: a.handle || a.id, platform: a.platform }))}
                  defaultAccountId={queueAccount || null}
                  allowPostNow={true}
                  preparePost={() => prepareEditorPost(effectiveClipId, true)}
                  onChanged={onRendered}
                />
              </div>
            )}
          </div>
        </section>
      </div>

      {/* Bottom: Interactive timeline */}
      <section className="ed-timeline-area" aria-label="Timeline">
        <div
          ref={tlRef}
          className="ed-timeline-rail"
          onClick={(e) => {
            const rect = e.currentTarget.getBoundingClientRect()
            const t = ctx.window.start + clamp((e.clientX - rect.left) / rect.width, 0, 1) * winSpan
            seekTo(t)
          }}
        >
          {wavePath && (
            <svg className="tl-wave" viewBox="0 0 1000 100" preserveAspectRatio="none">
              <path d={wavePath} fill="var(--amber)" opacity="0.28" />
            </svg>
          )}

          <div className="tl-shade" style={{ left: 0, width: `${pct(edit.start)}%` }} />
          <div className="tl-shade" style={{ left: `${pct(edit.end)}%`, right: 0 }} />

          {edit.remove_dead_space &&
            ctx.auto_cuts.map((c, idx) => {
              const disabled = edit.disabled_cuts.includes(idx)
              return (
                <div
                  key={`${c.start}-${idx}`}
                  className={`tl-cut ${disabled ? 'tl-cut-off' : 'tl-cut-on'}`}
                  style={{ left: `${pct(c.start)}%`, width: `${pct(c.end) - pct(c.start)}%` }}
                  title={disabled ? 'Click to cut pause' : 'Click to keep pause'}
                  onClick={(e) => {
                    e.stopPropagation()
                    toggleCut(idx)
                  }}
                />
              )
            })}

          <div className="tl-words">
            {ctx.words.map((w, i) => {
              const inside = w.start >= edit.start && w.end <= edit.end
              return (
                <span
                  key={`${w.start}-${i}`}
                  className={`tl-word ${inside ? '' : 'tl-word-out'}`}
                  style={{
                    left: `${pct(w.start)}%`,
                    width: `${Math.max(0.25, pct(w.end) - pct(w.start))}%`
                  }}
                  title={w.word}
                />
              )
            })}
          </div>

          <div
            className="tl-handle tl-handle-l"
            style={{ left: `${pct(edit.start)}%` }}
            onMouseDown={(e) => dragBound('start', e)}
            title="Drag clip start"
          />
          <div
            className="tl-handle tl-handle-r"
            style={{ left: `${pct(edit.end)}%` }}
            onMouseDown={(e) => dragBound('end', e)}
            title="Drag clip end"
          />
          <div className="tl-playhead" style={{ left: `${pct(playhead)}%` }} />
        </div>

        <div className="ed-track-row">
          <span className="ed-label">Visuals</span>
          <div ref={ovRailRef} className="ed-track-rail">
            {edit.overlays.length === 0 ? (
              <button
                type="button"
                className="ed-track-add"
                onClick={() => setTab('headline')}
              >
                <EdIcon name="plus" />
                <span>Add</span>
              </button>
            ) : (
              edit.overlays.map((o) => {
                const l = (o.start / clipDur) * 100
                const w = ((o.end - o.start) / clipDur) * 100
                return (
                  <div
                    key={o.id}
                    className={`ov-bar ${selectedOv === o.id ? 'ov-bar-sel' : ''}`}
                    style={{ left: `${l}%`, width: `${Math.max(3, w)}%` }}
                    title={o.query || 'visual'}
                    aria-label={o.query || 'visual'}
                    onMouseDown={(e) => dragOverlayBar(o, 'move', e)}
                  >
                    <span className="ov-edge" onMouseDown={(e) => dragOverlayBar(o, 'left', e)} />
                    <span className="ov-label">{o.query || 'visual'}</span>
                    <span className="ov-edge" onMouseDown={(e) => dragOverlayBar(o, 'right', e)} />
                  </div>
                )
              })
            )}
          </div>
        </div>

        <div className="ed-track-row">
          <span className="ed-label">Sound</span>
          <div
            ref={audRailRef}
            className="ed-track-rail"
            onDragOver={(e) => {
              if (e.dataTransfer.types.includes('application/x-publikclip-audio')) {
                e.preventDefault()
                e.dataTransfer.dropEffect = 'copy'
              }
            }}
            onDrop={handleAudioRailDrop}
          >
            {edit.audio.length === 0 ? (
              <button
                type="button"
                className="ed-track-add"
                onClick={() => {
                  setTab('sound')
                  setShowAudioLib(true)
                }}
              >
                <EdIcon name="plus" />
                <span>Add</span>
              </button>
            ) : (
              edit.audio.map((a) => {
                const dur = a.duration ?? clipDur - a.start
                const l = (a.start / clipDur) * 100
                const w = (dur / clipDur) * 100
                const lib = libraryIndex[a.library_id]
                return (
                  <div
                    key={a.id}
                    className={`aud-bar aud-bar-${a.kind} ${a.suggested ? 'aud-bar-sug' : ''} ${selectedAudio === a.id ? 'aud-bar-sel' : ''}`}
                    style={{ left: `${l}%`, width: `${Math.max(3, w)}%` }}
                    title={soundName(a.library_id, lib)}
                    aria-label={soundName(a.library_id, lib)}
                    onMouseDown={(e) => dragAudioBar(a, 'move', e)}
                  >
                    <span className="ov-edge" onMouseDown={(e) => dragAudioBar(a, 'left', e)} />
                    <span className="ov-label">{soundName(a.library_id, lib)}</span>
                    <span className="ov-edge" onMouseDown={(e) => dragAudioBar(a, 'right', e)} />
                  </div>
                )
              })
            )}
          </div>
        </div>
      </section>

      {showAudioLib && (
        <AudioPanel
          onClose={() => setShowAudioLib(false)}
          onLibraryChanged={reloadLibraryIndex}
          onAddToClip={(item) => addLibraryItemToClip(item, Math.max(0, relPlayhead))}
        />
      )}
    </div>
  )
}
