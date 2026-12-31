import { useCallback, useEffect, useRef, useState } from 'react'
import type { DragEvent } from 'react'
import { engineChoice } from '../accounts/engineChoice'
import { getCurrentWebview } from '@tauri-apps/api/webview'
import { open as openFileDialog } from '@tauri-apps/plugin-dialog'
import { openUrl } from '@tauri-apps/plugin-opener'
import { ai, api, dollars } from '../api'
import { VIDEO_EXTENSIONS, pickVideo } from '../files'
import {
  explainStop,
  FIRST_RUN_NOTE,
  fmtElapsed,
  holdLine,
  jobName,
  liveStage,
  needsDifferentVideo,
  PER_MINUTE_NOTE,
  runNeedsLine,
  runNeedsMicros,
  shortRunTimeLine,
  shortVideoCostLine,
  STAGE_LABELS,
  videoCostLine
} from '../runhelp'
import type { AiEngine, JobSummary, PublikStatus, StageProgress } from '../types'
import { BotActivity } from '../accounts/BotActivity'
import { BotState } from '../accounts/BotState'
import type { DeskFeed } from '../desk/useDesk'
import { Btn, Icon, TopBar } from '../desk/ui'
import type { Go } from '../desk/ui'
import { isTauriRuntime } from '../editor/bridge'
import { ENGINE_CAPTION_PRESETS, STUDIO_STAGES } from '../editor/styles'
import '../editor/editor.css'
import KeyModal from './KeyModal'
import { balanceLine } from './PublikCard'
import { PublikNotice } from './PublikNotice'
import Steps from './Steps'

const BRAINS: [string, string][] = [
  ['publik', 'Publik API'],
  ['claude', 'Claude Code'],
  ['gemini', 'Gemini key'],
  ['ollama', 'Local Ollama']
]

const STYLE_KEY = 'publikclip:studio:houseStyle'
const CAP_KEY = 'publikclip:studio:captions'
const readPref = (k: string): string | null => {
  try {
    return window.localStorage.getItem(k)
  } catch {
    return null
  }
}
const writePref = (k: string, v: string) => {
  try {
    window.localStorage.setItem(k, v)
  } catch {
    // Ignore storage errors in restricted previews.
  }
}

const RECENT_LIMIT = 6

interface Props {
  jobs: JobSummary[]
  running: boolean
  cancelling?: boolean
  /** The job the working run belongs to (a resumed job keeps its old status in the list until it ends). */
  activeJob?: string | null
  stages: Record<string, StageProgress>
  error: string | null
  failedStage?: string | null
  startedAt?: number | null
  videoSec?: number | null
  captionsInUse?: string | null
  onRun: (source: string, llm: string, captions: string, profile?: string) => void
  onRetry?: (llm: string) => void
  onChooseReplacement?: () => void
  onCancel?: () => void
  onDelete?: (job: JobSummary) => void
  go: Go
  /** Home is offered only where the bot can be read */
  showHome: boolean
  /** The bot reading, for the state in the top bar (AU7). */
  feed?: DeskFeed
  onOpenJob: (id: string) => void
  onResume: (id: string, llm?: string) => void
}

function shortWhen(iso?: string | null): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
}

function jobStateLabel(job: JobSummary, running: boolean, activeJob: string | null): { text: string; kind: string } {
  if (running && job.id === activeJob) return { text: 'working', kind: 'saving' }
  if (job.rendered) return { text: 'Open clips', kind: 'ready' }
  if (job.status === 'failed' && job.error) {
    const stop = explainStop(job.error)
    if (needsDifferentVideo(stop.kind)) return { text: 'Choose another video', kind: 'failed' }
    const stage = stop.stage && STAGE_LABELS[stop.stage]
    return { text: `Resume${stage ? ` · ${stage}` : ''}`, kind: 'failed' }
  }
  return { text: 'Resume', kind: 'saving' }
}

export default function Studio({
  jobs,
  running,
  cancelling = false,
  activeJob = null,
  stages,
  error,
  failedStage = null,
  startedAt = null,
  videoSec = null,
  captionsInUse = null,
  onRun,
  onRetry,
  onChooseReplacement,
  onCancel,
  onDelete,
  go,
  showHome,
  feed,
  onOpenJob,
  onResume
}: Props) {
  const [source, setSource] = useState('')
  const [llm, setLlm] = useState('publik')
  const [houseStyle, setHouseStyle] = useState(() => {
    const saved = readPref(STYLE_KEY)
    return saved === null ? true : saved === '1'
  })
  const [captions, setCaptions] = useState(() => readPref(CAP_KEY) ?? '')
  const [showKey, setShowKey] = useState(false)
  const [publik, setPublik] = useState<PublikStatus | null>(null)
  const [lowBalance, setLowBalance] = useState<PublikStatus | null>(null)
  const [checking, setChecking] = useState(false)
  const [ollamaUp, setOllamaUp] = useState<boolean | null>(null)
  const [showDetail, setShowDetail] = useState(false)
  const [now, setNow] = useState(() => Date.now())
  const [dragging, setDragging] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [showAllJobs, setShowAllJobs] = useState(false)
  const pickedBrain = useRef(false)
  const [claudeInstalled, setClaudeInstalled] = useState<boolean | null>(null)
  const [switchingPublik, setSwitchingPublik] = useState(false)

  /** The stored AI while a choice is on its way. */
  const storedEngine = useRef<string | null>(null)
  /** Refused: the chip goes back to the stored AI and the reason is said (UX72). */
  const storeEngine = useCallback(async (next: AiEngine, before: string) => {
    storedEngine.current ??= before
    const { answer: why, newest } = await engineChoice(() =>
      ai.setEngine(next).then(
        (res) => (res.ok ? null : res.error),
        (e) => (e instanceof Error ? e.message : String(e))
      )
    )
    if (why === null) storedEngine.current = next
    if (!newest) return
    if (why !== null) {
      setLlm(storedEngine.current)
      setNotice(`The AI did not change: ${why}`)
    }
    storedEngine.current = null
  }, [])

  const usePublik = useCallback(() => {
    const before = llm
    pickedBrain.current = true
    setLlm('publik')
    setLowBalance(null)
    if (!isTauriRuntime()) return
    setSwitchingPublik(true)
    void Promise.all([
      storeEngine('publik', before),
      api.publikSetChoice('publik').then(setPublik).catch(() => {})
    ]).finally(() => setSwitchingPublik(false))
  }, [llm, storeEngine])
  const fileInputRef = useRef<HTMLInputElement>(null)
  const errorRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    if (captionsInUse) setCaptions(captionsInUse)
  }, [captionsInUse])

  const refreshPublik = useCallback(() => {
    if (!isTauriRuntime()) return
    void api
      .publikRefresh()
      .catch(() => api.publikStatus())
      .then(setPublik)
      .catch(() => {})
  }, [])

  // First paint from local files (no network); refreshPublik replaces it with live server state.
  useEffect(() => {
    if (!isTauriRuntime()) return
    void api
      .publikStatus()
      .then((p) => setPublik((cur) => cur ?? p))
      .catch(() => {})
  }, [])

  useEffect(() => {
    if (!running) refreshPublik()
  }, [refreshPublik, running])

  // One setting for the editor and the bot (ai.engine): the saved choice, else the sign-in's.
  useEffect(() => {
    const provider = publik?.provider ?? null
    if (!isTauriRuntime()) {
      if (provider && !pickedBrain.current) setLlm(provider === 'publik' ? 'publik' : 'gemini')
      return
    }
    void ai
      .engine()
      .then((res) => {
        if (!res.ok) return
        setClaudeInstalled(res.claude_installed)
        if (!pickedBrain.current) setLlm(res.engine)
      })
      .catch(() => {})
  }, [publik?.provider])

  useEffect(() => {
    if (!isTauriRuntime() || llm !== 'ollama') return
    setOllamaUp(null)
    void api.checkOllama().then((o) => setOllamaUp(o.running)).catch(() => setOllamaUp(false))
  }, [llm])

  useEffect(() => {
    if (!running) return
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [running])

  useEffect(() => {
    setShowDetail(false)
    if (error) errorRef.current?.scrollIntoView({ block: 'nearest' })
  }, [error])

  const brainHint =
    isTauriRuntime() && llm === 'ollama' && ollamaUp === false
      ? 'Ollama is not running. Start Ollama or pick another AI.'
      : llm === 'claude' && claudeInstalled === false
        ? 'Claude Code is not installed. Install it or pick another AI.'
      : isTauriRuntime() && publik && llm === 'publik' && publik.provider !== 'publik'
        ? 'Connect Publik API in API keys to score with Publik.'
        : isTauriRuntime() && publik && llm === 'gemini' && !publik.has_gemini_key
          ? 'Add your Gemini key in API keys.'
          : null

  const launch = useCallback(
    async (src: string) => {
      const trimmed = src.trim()
      if (!trimmed || running || checking) return
      setNotice(null)
      setLowBalance(null)
      if (isTauriRuntime() && llm === 'publik') {
        setChecking(true)
        let p: PublikStatus | null = null
        try {
          p = await api.publikRefresh()
        } catch {
          p = await api.publikStatus().catch(() => null)
        }
        setChecking(false)
        if (p) setPublik(p)
        if (p && !p.signed_in && p.provider !== 'publik') {
          setShowKey(true)
          return
        }
        const needs = runNeedsMicros(Date.now())
        if (p && p.plan.kind !== 'plan' && p.balance_micros != null && p.balance_micros < needs) {
          setLowBalance(p)
          return
        }
      }
      if (isTauriRuntime() && llm === 'gemini') {
        const s = await api.setupState().catch(() => null)
        if (s && !s.has_gemini_key) {
          setShowKey(true)
          return
        }
      }
      onRun(trimmed, llm, captions, houseStyle ? 'autoclip' : 'default')
    },
    [captions, checking, houseStyle, llm, onRun, running]
  )

  const launchRef = useRef(launch)
  launchRef.current = launch

  useEffect(() => {
    if (!isTauriRuntime()) return
    let dead = false
    let unlisten: (() => void) | undefined
    void getCurrentWebview()
      .onDragDropEvent((ev) => {
        if (dead) return
        const p = ev.payload
        if (p.type === 'enter' || p.type === 'over') {
          setDragging(true)
        } else if (p.type === 'leave') {
          setDragging(false)
        } else if (p.type === 'drop') {
          setDragging(false)
          const hit = pickVideo(p.paths)
          if (hit) {
            setSource(hit)
            void launchRef.current(hit)
          } else if (p.paths.length) {
            setNotice('Drop a video file (mp4, mov, mkv, webm).')
          }
        }
      })
      .then((fn) => {
        if (dead) fn()
        else unlisten = fn
      })
    return () => {
      dead = true
      unlisten?.()
    }
  }, [])

  async function chooseFile() {
    if (running) return
    if (!isTauriRuntime()) {
      fileInputRef.current?.click()
      return
    }
    const picked = await openFileDialog({
      multiple: false,
      filters: [{ name: 'Video', extensions: [...VIDEO_EXTENSIONS] }]
    })
    if (typeof picked === 'string') {
      setSource(picked)
      setNotice(null)
      if (replaceVideo) onChooseReplacement?.()
    }
  }

  function handleBrowserDrop(e: DragEvent<HTMLDivElement>) {
    e.preventDefault()
    setDragging(false)
    if (running) return
    const files = Array.from(e.dataTransfer.files)
    if (!files.length) return
    const hit = pickVideo(files.map((f) => f.name))
    if (hit) {
      setSource(hit)
      setNotice(null)
      void launch(hit)
    } else {
      setNotice('Drop a video file (mp4, mov, mkv, webm).')
    }
  }

  const visibleJobs = showAllJobs ? jobs : jobs.slice(0, RECENT_LIMIT)
  const activeStage = STUDIO_STAGES.slice().reverse().find((st) => stages[st.key])
  const live = liveStage(stages)
  const stop = error ? explainStop(error, failedStage) : null
  const replaceVideo = stop && needsDifferentVideo(stop.kind)
  const researchShowsOwnEngine = stages.research?.reason === 'own_engine' && stages.research.status !== 'failed'
  const lastCall = publik?.last_call
  const needsCredit = llm === 'publik' && !!lastCall?.needs_credit && !error && !running
  const topUp = lastCall?.top_up_url ?? publik?.top_up_url ?? null
  const canRun = !running && !checking && !replaceVideo && source.trim() !== '' && brainHint === null
  const dropzoneClass = ['ed-dropzone', dragging && 'ed-dropzone-on',
    (error || running || jobs.length > 0) && 'ed-dropzone-compact'].filter(Boolean).join(' ')

  return (
    <div className="ed-studio dk">
      <TopBar here="studio" go={go} showHome={showHome}>
        {feed ? <BotState feed={feed} /> : <BotActivity />}
        {publik && (
          <span className="ed-studio-balance">
            {balanceLine(publik)}
          </span>
        )}
        <Btn icon="plug" onClick={() => setShowKey(true)}>
          API keys
        </Btn>
      </TopBar>
      <div className="ed-studio-in">
        <main className="ed-studio-main">
          <section
            className={dropzoneClass}
            onDragOver={(e) => {
              e.preventDefault()
              setDragging(true)
            }}
            onDragLeave={() => setDragging(false)}
            onDrop={handleBrowserDrop}
            aria-label="New clip job"
          >
            <div className="ed-source-row">
              <input
                type="text"
                className="ed-input"
                placeholder="Paste a video link or drop a file..."
                value={source}
                disabled={running}
                onChange={(e) => {
                  setSource(e.target.value)
                  if (notice) setNotice(null)
                  if (replaceVideo) onChooseReplacement?.()
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && canRun) void launch(source)
                }}
              />
              {running && onCancel ? (
                <button
                  type="button"
                  className="ed-btn ed-btn-lg ed-btn-cancel"
                  disabled={cancelling}
                  onClick={onCancel}
                >
                  <Icon name="close" />
                  {cancelling ? 'Cancelling...' : 'Cancel'}
                </button>
              ) : (
                <button
                  type="button"
                  className="ed-btn ed-btn-lg"
                  disabled={running}
                  onClick={() => void chooseFile()}
                >
                  <Icon name="folder" />
                  Choose file
                </button>
              )}
              <button
                type="button"
                className={`ed-btn ${replaceVideo ? '' : 'ed-btn-primary '}ed-btn-lg`}
                disabled={!canRun || Boolean(replaceVideo)}
                title={brainHint ?? undefined}
                onClick={() => void launch(source)}
              >
                <Icon name="cut" />
                {checking ? 'Checking...' : running ? 'Working...' : 'Make clips'}
              </button>
              <input
                ref={fileInputRef}
                type="file"
                accept={VIDEO_EXTENSIONS.map((x) => `.${x}`).join(',')}
                style={{ display: 'none' }}
                onChange={(e) => {
                  const f = e.target.files?.[0]
                  if (f) {
                    setSource(f.name)
                    setNotice(null)
                    if (replaceVideo) onChooseReplacement?.()
                  }
                }}
              />
            </div>

            <div className="ed-options-row">
              <div className="ed-opt-group">
                <span className="ed-label">AI</span>
                {BRAINS.map(([id, label]) => (
                  <button
                    key={id}
                    type="button"
                    className={`ed-chip ${llm === id ? 'ed-chip-on' : ''}`}
                    disabled={running}
                    onClick={() => {
                      const before = llm
                      pickedBrain.current = true
                      setLlm(id)
                      setLowBalance(null)
                      if (isTauriRuntime()) void storeEngine(id as AiEngine, before)
                    }}
                  >
                    {label}
                  </button>
                ))}
              </div>

              <div className="ed-opt-group">
                <span className="ed-label">Style</span>
                <button
                  type="button"
                  className={`ed-chip ${houseStyle ? 'ed-chip-on' : ''}`}
                  disabled={running}
                  onClick={() => {
                    setHouseStyle(true)
                    writePref(STYLE_KEY, '1')
                    if (captions === 'classic') {
                      setCaptions('')
                      writePref(CAP_KEY, '')
                    }
                  }}
                >
                  Auto
                </button>
                <button
                  type="button"
                  className={`ed-chip ${!houseStyle ? 'ed-chip-on' : ''}`}
                  disabled={running}
                  onClick={() => {
                    setHouseStyle(false)
                    writePref(STYLE_KEY, '0')
                    if (!captions) {
                      setCaptions('classic')
                      writePref(CAP_KEY, 'classic')
                    }
                  }}
                >
                  Plain
                </button>
              </div>

              <div className="ed-opt-group">
                <span className="ed-label">Captions</span>
                <select
                  aria-label="Caption style"
                  className="ed-select"
                  value={captions}
                  disabled={running}
                  onChange={(e) => {
                    setCaptions(e.target.value)
                    writePref(CAP_KEY, e.target.value)
                  }}
                >
                  {houseStyle && <option value="">Auto (default)</option>}
                  {ENGINE_CAPTION_PRESETS.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.label}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            {llm !== 'publik' && !researchShowsOwnEngine && (
              <PublikNotice
                where="engine"
                busy={switchingPublik}
                onUse={usePublik}
              />
            )}

            {!running && !error && (
              <details className="ed-run-note">
                <summary>
                  Est. 2-4 min/min{llm === 'publik' ? ` · ${shortVideoCostLine(now)}` : ' · Local steps free'}
                </summary>
                <p>
                  {jobs.some((j) => j.rendered) ? PER_MINUTE_NOTE : FIRST_RUN_NOTE}
                  {llm === 'publik' &&
                    ` Scoring one video with Publik API costs ${videoCostLine(now)}. Local steps cost nothing.`}
                </p>
              </details>
            )}
            {brainHint && <div className="ed-banner ed-banner-warn">{brainHint}</div>}
            {notice && <div className="ed-banner ed-banner-warn">{notice}</div>}
            {lowBalance && !running && (
              <div className="ed-banner ed-banner-warn ed-banner-col">
                <span>
                  <strong>Publik balance: {dollars(lowBalance.balance_micros ?? 0)}.</strong> Scoring costs{' '}
                  {videoCostLine(now)} with up to {holdLine(now)} held during calls (needs about {runNeedsLine(now)}).
                </span>
                <div className="ed-row">
                  {lowBalance.top_up_url && (
                    <button
                      type="button"
                      className="ed-btn ed-btn-sm ed-btn-primary"
                      onClick={() => void openUrl(lowBalance.top_up_url)}
                    >
                      Add credit
                    </button>
                  )}
                  {lowBalance.plans_url && (
                    <button
                      type="button"
                      className="ed-btn ed-btn-sm"
                      onClick={() => void openUrl(lowBalance.plans_url!)}
                    >
                      See plans
                    </button>
                  )}
                  <button type="button" className="ed-btn ed-btn-sm" onClick={() => setShowKey(true)}>
                    Use my own key
                  </button>
                  <button
                    type="button"
                    className="ed-btn ed-btn-sm"
                    onClick={() => {
                      setLowBalance(null)
                      onRun(source.trim(), llm, captions)
                    }}
                  >
                    Start anyway
                  </button>
                  <button type="button" className="ed-btn ed-btn-sm" onClick={() => setLowBalance(null)}>
                    Cancel
                  </button>
                </div>
              </div>
            )}
          </section>

          {stop && !running && (
            <div
              ref={errorRef}
              className="ed-banner ed-banner-err ed-banner-col"
              role="alert"
            >
              <div className="ed-row ed-row-between">
                <div>
                  <strong>{stop.title}</strong>
                  {stop.advice && stop.kind !== 'file' && <div className="ed-stop-advice">{stop.advice}</div>}
                </div>
                <div className="ed-row">
                  {replaceVideo && (
                    <button type="button" className="ed-btn ed-btn-sm ed-btn-primary" onClick={() => void chooseFile()}>
                      Choose another file
                    </button>
                  )}
                  {!replaceVideo && onRetry && (
                    <button
                      type="button"
                      className="ed-btn ed-btn-sm ed-btn-primary"
                      disabled={!!brainHint}
                      onClick={() => onRetry(llm)}
                    >
                      Try again
                    </button>
                  )}
                  {!replaceVideo && !onRetry && jobs[0] && !jobs[0].rendered && (
                    <button
                      type="button"
                      className="ed-btn ed-btn-sm"
                      disabled={!!brainHint}
                      onClick={() => onResume(jobs[0].id, llm)}
                    >
                      Resume job
                    </button>
                  )}
                  {stop.kind === 'credit' && topUp && (
                    <button type="button" className="ed-btn ed-btn-sm" onClick={() => void openUrl(topUp)}>
                      Add credit
                    </button>
                  )}
                  {(stop.kind === 'credit' || stop.kind === 'signin') && (
                    <button type="button" className="ed-btn ed-btn-sm" onClick={() => setShowKey(true)}>
                      API keys
                    </button>
                  )}
                  {!replaceVideo && stop.detail && (
                    <button
                      type="button"
                      className="ed-btn ed-btn-sm"
                      onClick={() => setShowDetail((v) => !v)}
                    >
                      {showDetail ? 'Hide details' : 'Show details'}
                    </button>
                  )}
                </div>
              </div>
              {!replaceVideo && showDetail && stop.detail && (
                <pre className="mono ed-stop-detail">
                  {stop.detail}
                </pre>
              )}
            </div>
          )}

          {needsCredit && (
            <div className="ed-banner ed-banner-warn">
              <span>Your Publik balance ran low on the last scoring call.</span>
              <div className="ed-row">
                {topUp && (
                  <button type="button" className="ed-btn ed-btn-sm ed-btn-primary" onClick={() => void openUrl(topUp)}>
                    Add credit
                  </button>
                )}
                <button type="button" className="ed-btn ed-btn-sm" onClick={() => setShowKey(true)}>
                  API keys
                </button>
              </div>
            </div>
          )}

          {!replaceVideo && (running || Object.keys(stages).length > 0) && (
            <Steps
              stages={stages}
              running={running}
              error={error}
              failedStage={failedStage ?? live}
              heading={
                running
                  ? `${activeStage ? activeStage.label : 'Starting job'}${startedAt ? ` · ${fmtElapsed(now - startedAt)}` : ''}`
                  : 'Last run progress'
              }
              meta={[
                running
                  ? videoSec
                    ? shortRunTimeLine(videoSec)
                    : 'Est. 2-4 min/min of video'
                  : null,
                running && llm === 'publik' ? shortVideoCostLine(now) : null
              ]
                .filter(Boolean)
                .join(' · ')}
              onUsePublik={usePublik}
              switchingPublik={switchingPublik}
            />
          )}

          <section className={visibleJobs.length === 0 ? 'ed-recent ed-recent-empty' : 'ed-recent'} aria-label="Recent jobs">
            <div className="ed-section-head">
              <span className="ed-section-title">Recent jobs</span>
              {jobs.length > RECENT_LIMIT && (
                <button
                  type="button"
                  className="ed-btn ed-btn-sm"
                  onClick={() => setShowAllJobs((v) => !v)}
                >
                  {showAllJobs ? 'Show fewer' : `Show all (${jobs.length})`}
                </button>
              )}
            </div>

            {visibleJobs.length === 0 ? (
              <div className="ed-jobs-empty">
                <p>No jobs yet. Paste a link or drop a video above.</p>
              </div>
            ) : (
              <ul className="ed-jobs">
                {visibleJobs.map((job, idx) => {
                  const st = jobStateLabel(job, running, activeJob)
                  const replace = job.error && needsDifferentVideo(explainStop(job.error).kind)
                  return (
                    <li key={job.id || `job-${idx}`} className="ed-job-item">
                      <button
                        type="button"
                        className="ed-job-row"
                        disabled={running}
                        onClick={() => {
                          if (job.rendered) onOpenJob(job.id)
                          else if (replace) void chooseFile()
                          else onResume(job.id, llm)
                        }}
                      >
                        <span className="ed-job-title">{jobName(job)}</span>
                        <span className="ed-job-time">
                          {shortWhen(job.started_at)}
                        </span>
                        <span className={`ed-state ed-state-${st.kind}`}>
                          {st.text}
                        </span>
                      </button>
                      {onDelete && (
                        <button
                          type="button"
                          className="ed-job-del"
                          aria-label={`Delete ${jobName(job)}`}
                          title="Delete this session"
                          disabled={cancelling}
                          onClick={() => onDelete(job)}
                        >
                          &times;
                        </button>
                      )}
                    </li>
                  )
                })}
              </ul>
            )}
          </section>
        </main>
      </div>

      {showKey && (
        <KeyModal
          onClose={() => {
            setShowKey(false)
            refreshPublik()
          }}
        />
      )}
    </div>
  )
}
