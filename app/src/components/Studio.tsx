import { useCallback, useEffect, useRef, useState } from 'react'
import type { DragEvent } from 'react'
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
  liveStage,
  PER_MINUTE_NOTE,
  runNeedsLine,
  runNeedsMicros,
  runTimeLine,
  STAGE_LABELS,
  videoCostLine
} from '../runhelp'
import type { AiEngine, JobSummary, PublikStatus, StageProgress, UpdateNotice } from '../types'
import { Btn, Icon } from '../desk/ui'
import type { Go, Screen } from '../desk/ui'
import { isTauriRuntime } from '../editor/bridge'
import { ENGINE_CAPTION_PRESETS, STUDIO_STAGES } from '../editor/styles'
import '../editor/editor.css'
import KeyModal from './KeyModal'
import { balanceLine } from './PublikCard'
import { PublikNotice } from './PublikNotice'
import Steps from './Steps'

const BRAINS: [string, string][] = [
  ['publik', 'Publik API'],
  ['claude', 'My Claude Code'],
  ['gemini', 'My Gemini key'],
  ['ollama', 'Ollama']
]

const RECENT_LIMIT = 6

interface Props {
  jobs: JobSummary[]
  running: boolean
  activeJob?: string | null
  stages: Record<string, StageProgress>
  error: string | null
  failedStage?: string | null
  startedAt?: number | null
  videoSec?: number | null
  captionsInUse?: string | null
  onRun: (source: string, llm: string, captions: string) => void
  onRetry?: (llm: string) => void
  go: Go
  /** Home is offered only where the bot can be read */
  showHome: boolean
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
  if (running && job.id === activeJob) return { text: 'Working', kind: 'saving' }
  if (job.rendered) return { text: 'Open clips', kind: 'ready' }
  if (job.status === 'failed' && job.error) {
    const stage = explainStop(job.error).stage
    return { text: `Stopped${stage ? ` (${STAGE_LABELS[stage] ?? stage})` : ''} · Resume`, kind: 'failed' }
  }
  if (running && (job.status === 'running' || job.status === 'pending')) return { text: 'Working', kind: 'saving' }
  return { text: 'Resume', kind: 'saving' }
}

export default function Studio({
  jobs,
  running,
  activeJob = null,
  stages,
  error,
  failedStage = null,
  startedAt = null,
  videoSec = null,
  captionsInUse = null,
  onRun,
  onRetry,
  go,
  showHome,
  onOpenJob,
  onResume
}: Props) {
  const [source, setSource] = useState('')
  const [llm, setLlm] = useState('publik')
  const [captions, setCaptions] = useState('classic')
  const [showKey, setShowKey] = useState(false)
  const [publik, setPublik] = useState<PublikStatus | null>(null)
  const [lowBalance, setLowBalance] = useState<PublikStatus | null>(null)
  const [checking, setChecking] = useState(false)
  const [ollamaUp, setOllamaUp] = useState<boolean | null>(null)
  const [showDetail, setShowDetail] = useState(false)
  const [now, setNow] = useState(() => Date.now())
  const [dragging, setDragging] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [update, setUpdate] = useState<UpdateNotice | null>(null)
  const [showAllJobs, setShowAllJobs] = useState(false)
  const pickedBrain = useRef(false)
  const [claudeInstalled, setClaudeInstalled] = useState<boolean | null>(null)
  const [switchingPublik, setSwitchingPublik] = useState(false)

  const usePublik = useCallback(() => {
    pickedBrain.current = true
    setLlm('publik')
    setLowBalance(null)
    if (!isTauriRuntime()) return
    setSwitchingPublik(true)
    void Promise.all([
      ai.setEngine('publik').catch(() => {}),
      api.publikSetChoice('publik').then(setPublik).catch(() => {})
    ]).finally(() => setSwitchingPublik(false))
  }, [])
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
    if (!isTauriRuntime()) return
    void api.checkUpdate().then((u) => {
      if (u.update_available) setUpdate(u)
    }).catch(() => {})
  }, [])

  useEffect(() => {
    if (!running) return
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [running])

  useEffect(() => {
    setShowDetail(false)
    if (error) errorRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' })
  }, [error])

  const brainHint =
    isTauriRuntime() && llm === 'ollama' && ollamaUp === false
      ? 'Ollama is not running on this computer. Start it or pick another AI option.'
      : llm === 'claude' && claudeInstalled === false
        ? 'Claude Code is not installed on this computer. Install it or pick another AI option.'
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
        if (p && !p.signed_in) {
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
      onRun(trimmed, llm, captions)
    },
    [captions, checking, llm, onRun, running]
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

  const navItems: { id: Screen; label: string; icon: 'home' | 'clips' | 'target' | 'research' | 'cut' }[] = [
    ...(showHome ? [{ id: 'home' as Screen, label: 'Home', icon: 'home' as const }] : []),
    { id: 'clips', label: 'Clips', icon: 'clips' },
    { id: 'campaigns', label: 'Campaigns', icon: 'target' },
    { id: 'research', label: 'Research', icon: 'research' },
    { id: 'studio', label: 'Studio', icon: 'cut' }
  ]

  const visibleJobs = showAllJobs ? jobs : jobs.slice(0, RECENT_LIMIT)
  const activeStage = STUDIO_STAGES.slice().reverse().find((st) => stages[st.key])
  const live = liveStage(stages)
  const stop = error ? explainStop(error, failedStage) : null
  const lastCall = publik?.last_call
  const needsCredit = llm === 'publik' && !!lastCall?.needs_credit && !error && !running
  const topUp = lastCall?.top_up_url ?? publik?.top_up_url ?? null
  const canRun = !running && !checking && source.trim() !== '' && brainHint === null

  return (
    <div className="ed-studio">
      <div className="ed-studio-in">
        <header className="ed-studio-head">
          <div className="ed-studio-mark">
            <span className="dot" />
            <span>publikclip</span>
          </div>
          <nav className="ed-studio-nav" aria-label="Main">
            {navItems.map((n) => (
              <button
                key={n.id}
                type="button"
                className="dk-nav-btn"
                aria-current={n.id === 'studio' ? 'page' : undefined}
                onClick={() => n.id !== 'studio' && go(n.id)}
              >
                <Icon name={n.icon} />
                {n.label}
              </button>
            ))}
          </nav>
          <div className="ed-studio-nav-right">
            {publik && (
              <span className="ed-num" style={{ fontSize: 12, color: 'var(--dim)' }}>
                {balanceLine(publik)}
              </span>
            )}
            <Btn icon="plug" onClick={() => setShowKey(true)}>
              API keys
            </Btn>
          </div>
        </header>

        <main className="ed-studio-main">
          {update?.update_available && update.url && (
            <div className="ed-banner ed-banner-warn">
              <span>
                Update v{update.latest} available (running v{update.current}).
              </span>
              <div className="ed-row">
                <button
                  type="button"
                  className="ed-btn ed-btn-sm"
                  onClick={() => {
                    if (isTauriRuntime()) void openUrl(update.url)
                    else window.open(update.url, '_blank', 'noopener,noreferrer')
                  }}
                >
                  Download
                </button>
                <button type="button" className="ed-btn ed-btn-sm" onClick={() => setUpdate(null)}>
                  Later
                </button>
              </div>
            </div>
          )}

          <section
            className={`ed-dropzone ${dragging ? 'ed-dropzone-on' : ''}`}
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
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && canRun) void launch(source)
                }}
              />
              <button
                type="button"
                className="ed-btn ed-btn-lg"
                disabled={running}
                onClick={() => void chooseFile()}
              >
                Choose file
              </button>
              <button
                type="button"
                className="ed-btn ed-btn-primary ed-btn-lg"
                disabled={!canRun}
                title={brainHint ?? undefined}
                onClick={() => void launch(source)}
              >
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
                      pickedBrain.current = true
                      setLlm(id)
                      setLowBalance(null)
                      if (isTauriRuntime()) {
                        void ai.setEngine(id as AiEngine).catch(() => {})
                      }
                    }}
                  >
                    {label}
                  </button>
                ))}
                {llm === 'publik' && publik?.top_up_url && (
                  <button
                    type="button"
                    className="ed-btn ed-btn-sm"
                    onClick={() => {
                      if (isTauriRuntime()) void openUrl(publik.top_up_url)
                      else window.open(publik.top_up_url, '_blank', 'noopener,noreferrer')
                    }}
                  >
                    Add balance
                  </button>
                )}
              </div>

              <div className="ed-opt-group">
                <span className="ed-label">Captions</span>
                <select
                  aria-label="Caption style"
                  className="ed-select"
                  value={captions}
                  disabled={running}
                  onChange={(e) => setCaptions(e.target.value)}
                >
                  {ENGINE_CAPTION_PRESETS.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.label}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            {llm !== 'publik' && (
              <PublikNotice
                where="engine"
                busy={switchingPublik}
                onUse={usePublik}
              />
            )}

            {!running && !error && (
              <p style={{ fontSize: 12, color: 'var(--dim)' }}>
                {jobs.some((j) => j.rendered) ? PER_MINUTE_NOTE : FIRST_RUN_NOTE}
                {llm === 'publik' &&
                  ` Scoring one video with Publik API costs ${videoCostLine(now)}. Local steps cost nothing.`}
              </p>
            )}
            {brainHint && <div className="ed-banner ed-banner-warn">{brainHint}</div>}
            {notice && <div className="ed-banner ed-banner-warn">{notice}</div>}
            {lowBalance && !running && (
              <div className="ed-banner ed-banner-warn" style={{ flexDirection: 'column', alignItems: 'stretch' }}>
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
              className="ed-banner ed-banner-err"
              role="alert"
              style={{ flexDirection: 'column', alignItems: 'stretch' }}
            >
              <div className="ed-row" style={{ justifyContent: 'space-between' }}>
                <div>
                  <strong>{stop.title}</strong>
                  {stop.advice && <div style={{ fontSize: 12, color: 'var(--text)', marginTop: 2 }}>{stop.advice}</div>}
                </div>
                <div className="ed-row">
                  {stop.kind !== 'file' && stop.kind !== 'audio' && onRetry && (
                    <button
                      type="button"
                      className="ed-btn ed-btn-sm ed-btn-primary"
                      disabled={!!brainHint}
                      onClick={() => onRetry(llm)}
                    >
                      Try again
                    </button>
                  )}
                  {stop.kind !== 'file' && stop.kind !== 'audio' && !onRetry && jobs[0] && !jobs[0].rendered && (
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
                  {stop.detail && (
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
              {showDetail && stop.detail && (
                <pre className="mono" style={{ fontSize: 11, color: 'var(--dim)', whiteSpace: 'pre-wrap' }}>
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

          {(running || Object.keys(stages).length > 0) && (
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
                    ? runTimeLine(videoSec)
                    : jobs.some((j) => j.rendered)
                      ? PER_MINUTE_NOTE
                      : FIRST_RUN_NOTE
                  : null,
                running && llm === 'publik' ? videoCostLine(now) : null
              ]
                .filter(Boolean)
                .join(' · ')}
              onUsePublik={usePublik}
              switchingPublik={switchingPublik}
            />
          )}

          <section aria-label="Recent jobs">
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
              <p style={{ fontSize: 13, color: 'var(--dim)' }}>
                No jobs yet. Paste a link or drop a video above.
              </p>
            ) : (
              <ul className="ed-jobs">
                {visibleJobs.map((job) => {
                  const st = jobStateLabel(job, running, activeJob)
                  return (
                    <li key={job.id}>
                      <button
                        type="button"
                        className="ed-job-row"
                        disabled={running}
                        onClick={() =>
                          job.rendered ? onOpenJob(job.id) : onResume(job.id, llm)
                        }
                      >
                        <span className="ed-job-title">{job.title || job.id}</span>
                        <span className="ed-job-id">
                          {job.started_at ? shortWhen(job.started_at) : job.id}
                        </span>
                        <span className={`ed-state ed-state-${st.kind}`}>
                          {st.text}
                        </span>
                      </button>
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
