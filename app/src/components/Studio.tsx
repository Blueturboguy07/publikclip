import { useCallback, useEffect, useRef, useState } from 'react'
import { getCurrentWebview } from '@tauri-apps/api/webview'
import { open as openFileDialog } from '@tauri-apps/plugin-dialog'
import { openUrl } from '@tauri-apps/plugin-opener'
import { api, dollars } from '../api'
import { VIDEO_EXTENSIONS, pickVideo } from '../files'
import {
  FIRST_RUN_NOTE, PER_MINUTE_NOTE, STAGE_LABELS, STAGE_ORDER, explainStop, fmtElapsed, runTimeLine,
  videoCostLine, runNeedsMicros, runNeedsLine, holdLine
} from '../runhelp'
import type { JobSummary, PublikStatus, UpdateNotice } from '../types'
import KeyModal from './KeyModal'
import { balanceLine } from './PublikCard'

const BRAINS: [string, string][] = [
  ['publik', 'publik API'],
  ['gemini', 'my Gemini key'],
  ['ollama', 'ollama']
]

const CAPTION_PRESETS = ['classic', 'beast', 'hormozi', 'minimal', 'karaoke-pop']

interface Props {
  jobs: JobSummary[]
  running: boolean
  /** The job the working run belongs to (a resumed job keeps its old status in the list until it ends). */
  activeJob?: string | null
  stages: Record<string, { fraction: number; message: string }>
  error: string | null
  /** the step that was running when the run stopped */
  failedStage: string | null
  /** Date.now() when the current run started */
  startedAt: number | null
  /** the video's length, known after INGEST */
  videoSec: number | null
  /** a restyle from the clip view sets the caption style the run uses */
  captionsInUse: string | null
  onRun: (source: string, llm: string, captions: string) => void
  onRetry: (llm: string) => void
  onOpenLoop: () => void
  onOpenJob: (id: string) => void
  onResume: (id: string, llm?: string) => void
  onCancel: () => void
  onDelete: (id: string) => void
}

/** "Dec 11, 3:15 PM" from "2026-12-11T15:15:02" (local time). */
function shortWhen(iso?: string | null): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  return d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
}

/** What a SESSIONS row says about its job, always visible (not only on hover). */
function jobState(job: JobSummary, running: boolean, activeJob: string | null): string {
  if (running && job.id === activeJob) return 'working'
  if (job.rendered) return 'done · open'
  if (job.status === 'failed' && job.error) {
    const stage = explainStop(job.error).stage
    return `stopped${stage ? ` at ${STAGE_LABELS[stage] ?? stage}` : ''} · resume`
  }
  // A cancelled run keeps 'running' on disk: only the active job (above) is working.
  if (running && !activeJob && job.status === 'pending') return 'working'
  return 'not finished · resume'
}

export default function Studio({
  jobs, running, activeJob, stages, error, failedStage, startedAt, videoSec, captionsInUse,
  onRun, onRetry, onOpenLoop, onOpenJob, onResume, onCancel, onDelete
}: Props) {
  const [source, setSource] = useState('')
  const [llm, setLlm] = useState('publik')
  const [captions, setCaptions] = useState('classic')
  // A restyle runs with the style picked in the clip view: show that one here.
  useEffect(() => {
    if (captionsInUse) setCaptions(captionsInUse)
  }, [captionsInUse])
  // The balance check before the long local work (CUT IT with publik API).
  const [lowBalance, setLowBalance] = useState<PublikStatus | null>(null)
  const [checking, setChecking] = useState(false)
  const [ollamaUp, setOllamaUp] = useState<boolean | null>(null)
  const [showDetail, setShowDetail] = useState(false)
  const [now, setNow] = useState(() => Date.now())
  const errorRef = useRef<HTMLElement | null>(null)
  const [showKey, setShowKey] = useState(false)
  const [publik, setPublik] = useState<PublikStatus | null>(null)
  const [dragging, setDragging] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  // A newer build exists (one GET on launch; offline this stays null).
  const [update, setUpdate] = useState<UpdateNotice | null>(null)
  useEffect(() => {
    api
      .checkUpdate()
      .then((u) => setUpdate(u.update_available ? u : null))
      .catch(() => {})
  }, [])
  const pickedBrain = useRef(false)
  const [toDelete, setToDelete] = useState<JobSummary | null>(null)
  // The drag-drop listener is registered once; it reads this instead of
  // re-subscribing (and missing a drop) every time a run starts or ends.
  const runningRef = useRef(running)
  runningRef.current = running

  const chooseFile = useCallback(async () => {
    try {
      const picked = await openFileDialog({
        multiple: false,
        directory: false,
        filters: [{ name: 'Video', extensions: VIDEO_EXTENSIONS }]
      })
      if (typeof picked === 'string') {
        setSource(picked)
        setNotice(null)
      }
    } catch (err) {
      setNotice(`Couldn't open the file picker: ${String(err)}`)
    }
  }, [])

  // Tauri takes over file drops on the window, so the DOM never sees a
  // `drop` with file paths — the webview's own drag-drop event is the only
  // way to learn where the file is.
  useEffect(() => {
    let unlisten: (() => void) | undefined
    let disposed = false
    getCurrentWebview()
      .onDragDropEvent((event) => {
        const drag = event.payload
        if (drag.type === 'enter' || drag.type === 'over') {
          if (!runningRef.current) setDragging(true)
        } else if (drag.type === 'leave') {
          setDragging(false)
        } else if (drag.type === 'drop') {
          setDragging(false)
          if (runningRef.current) return
          const video = pickVideo(drag.paths)
          if (video) {
            setSource(video)
            setNotice(null)
          } else {
            setNotice("That isn't a video file. Drop an MP4, MOV, MKV or WEBM.")
          }
        }
      })
      .then((stop) => {
        if (disposed) stop()
        else unlisten = stop
      })
      .catch(() => {})
    return () => {
      disposed = true
      unlisten?.()
    }
  }, [])

  // Ask the server (GET /wallet) through the publik module: the plan or the
  // balance may have changed in the browser. Offline, the last wallet stays.
  const refreshPublik = useCallback(() => {
    api
      .publikRefresh()
      .catch(() => api.publikStatus())
      .then(setPublik)
      .catch(() => {})
  }, [])

  // First paint from the files (no network); the refresh below replaces it.
  useEffect(() => {
    api
      .publikStatus()
      .then((p) => setPublik((cur) => cur ?? p))
      .catch(() => {})
  }, [])

  // On mount and after every run (maybe ended on a 402): ask the server.
  useEffect(() => {
    if (!running) refreshPublik()
  }, [running, refreshPublik])

  // The default brain follows the stored pay choice: publik API (the gate
  // stores it at sign-in, or Connect your plan), the own Gemini key after Use
  // my own key. Once the user picks a brain this session, the picker is theirs.
  const provider = publik?.provider ?? null
  useEffect(() => {
    if (!provider || pickedBrain.current) return
    setLlm(provider === 'publik' ? 'publik' : 'gemini')
  }, [provider])

  // Why the picked brain cannot run yet, or null. The Rust side refuses the
  // same cases (publik_gate::require_provider), so this is only the hint.
  // Ollama is picked: is it running on this computer?
  useEffect(() => {
    if (llm !== 'ollama') return
    setOllamaUp(null)
    api.checkOllama().then((o) => setOllamaUp(o.running)).catch(() => setOllamaUp(false))
  }, [llm])

  const brainHint =
    llm === 'ollama' && ollamaUp === false
      ? 'Ollama is not running on this computer. Install it from ollama.com and start it, or pick another brain.'
    : !publik ? null
    : llm === 'publik' && publik.provider !== 'publik'
      ? 'Choose publik to pay for AI in brain & keys to score with publik API.'
      : llm === 'gemini' && !publik.has_gemini_key
        ? 'Add your Gemini key in brain & keys.'
        : null
  const canRun = !running && !checking && source.trim() !== '' && brainHint === null
  const lastCall = publik?.last_call
  const needsCredit = llm === 'publik' && !!lastCall?.needs_credit && !error
  const topUp = lastCall?.top_up_url ?? publik?.top_up_url ?? null
  const stop = error ? explainStop(error, failedStage) : null

  // The clock for "Running for ..."
  useEffect(() => {
    if (!running) return
    const t = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(t)
  }, [running])

  // A new stop: bring the box into view (it was below the window edge) and fold the details.
  useEffect(() => {
    setShowDetail(false)
    if (error) errorRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' })
  }, [error])

  /**
   * CUT IT. With publik API, read the real balance first (GET /wallet): with
   * no plan and less balance than one video's scoring, say so BEFORE the long
   * local work (blind test: a $0.00 account ran 29 minutes, then stopped at JUDGE).
   */
  const cutIt = useCallback(async () => {
    const src = source.trim()
    if (!src) return
    if (llm !== 'publik') {
      onRun(src, llm, captions)
      return
    }
    setChecking(true)
    let p: PublikStatus | null = null
    try {
      p = await api.publikRefresh()
    } catch {
      p = await api.publikStatus().catch(() => null)
    }
    setChecking(false)
    if (p) setPublik(p)
    // The whole job, not only the first call: every scoring call must find
    // its hold free, up to the last one.
    const needs = runNeedsMicros(Date.now())
    if (p && p.plan.kind !== 'plan' && p.balance_micros != null && p.balance_micros < needs) {
      setLowBalance(p)
      return
    }
    onRun(src, llm, captions)
  }, [source, llm, captions, onRun])

  const live = STAGE_ORDER.find((n) => stages[n] && stages[n].fraction < 1) ?? null

  return (
    <div className="studio">
      <div className="grain" />
      {update && (
        <section className="publik-banner update-banner">
          <span className="led led-half" />
          <div>
            <strong>publikclip {update.latest} is out.</strong> You have {update.current}.
            <div className="publik-actions">
              <button className="btn-secondary" onClick={() => openUrl(update.url)}>
                Download
              </button>
              <button className="btn-ghost" onClick={() => setUpdate(null)}>
                Later
              </button>
            </div>
          </div>
        </section>
      )}
      {showKey && (
        <KeyModal
          onClose={() => {
            setShowKey(false)
            refreshPublik()
          }}
        />
      )}
      {toDelete && (
        <div className="modal-scrim quit-scrim" role="dialog" aria-modal="true">
          <div className="modal quit-modal">
            <h3>Delete this session?</h3>
            <p>
              “{toDelete.title ?? toDelete.id}” and its clips are removed from publikclip. Your own
              video and the clips you saved to Downloads stay.
            </p>
            <div className="publik-actions">
              <button className="btn-primary" onClick={() => setToDelete(null)}>
                Keep it
              </button>
              <button
                className="btn-ghost"
                onClick={() => {
                  onDelete(toDelete.id)
                  setToDelete(null)
                }}
              >
                Delete
              </button>
            </div>
          </div>
        </div>
      )}
      <aside className="rail">
        <header className="rail-brand">
          <span className="rail-logo">publikclip</span>
          <span className="rail-sub">the clipper that shows its work</span>
        </header>
        <div className="rail-jobs">
          <p className="rail-label">SESSIONS</p>
          {jobs.length === 0 && <p className="rail-empty">nothing yet</p>}
          {jobs.map((job) => (
            <div className="rail-row" key={job.id}>
              <button
                className={`rail-job ${job.rendered ? '' : 'partial'}`}
                onClick={() => (job.rendered ? onOpenJob(job.id) : onResume(job.id, llm))}
                disabled={running}
                title={
                  (job.rendered ? 'Open the clips' : 'Continue from the last finished step') +
                  (job.source ? `\n${job.source}` : '')
                }
              >
                <span className={`led ${running && job.id === activeJob ? 'led-half' : job.rendered ? 'led-on' : job.status === 'failed' ? 'led-err' : 'led-half'}`} />
                <span className="rail-job-text">
                  <span className="rail-job-title">{job.title ?? job.id}</span>
                  <span className="rail-job-hint">
                    {jobState(job, running, activeJob ?? null)}
                    {job.started_at ? ` · ${shortWhen(job.started_at)}` : ''}
                  </span>
                </span>
              </button>
              <button
                className="rail-delete"
                aria-label={`Delete ${job.title ?? job.id}`}
                title="Delete this session"
                disabled={running && job.id === activeJob}
                onClick={() => setToDelete(job)}
              >
                ✕
              </button>
            </div>
          ))}
        </div>
        <footer className="rail-foot">
          {publik && (
            <p className="rail-balance mono">
              {publik.handle ? `@${publik.handle} · ` : ''}
              {balanceLine(publik)}
            </p>
          )}
          <button className="btn-ghost" onClick={() => setShowKey(true)}>
            ◈ brain &amp; keys
          </button>
          <button className="btn-ghost" onClick={onOpenLoop}>
            ⟳ instagram loop
          </button>
        </footer>
      </aside>

      <main className="stage-area">
        {dragging && (
          <div className="drop-overlay" aria-hidden="true">
            <span className="drop-overlay-text">DROP A VIDEO TO LOAD IT</span>
          </div>
        )}
        <section className="input-block">
          <h1 className="input-heading">
            FEED IT<span className="amber"> AN HOUR.</span>
          </h1>
          <div className="input-row">
            <input
              value={source}
              onChange={(e) => {
                setSource(e.target.value)
                setNotice(null)
              }}
              onKeyDown={(e) => e.key === 'Enter' && canRun && cutIt()}
              placeholder="Paste a YouTube URL, or drop a video here"
              disabled={running}
            />
            <button className="btn-secondary" onClick={chooseFile} disabled={running}>
              CHOOSE FILE
            </button>
            <button
              className="btn-primary"
              onClick={cutIt}
              disabled={!canRun}
              title={brainHint ?? undefined}
            >
              {running ? 'WORKING' : checking ? 'CHECKING…' : 'CUT IT'}
            </button>
          </div>
          {notice && <p className="input-notice mono">{notice}</p>}
          {!running && !error && (
            <p className="run-estimate">
              {jobs.some((j) => j.rendered) ? PER_MINUTE_NOTE : FIRST_RUN_NOTE}
              {llm === 'publik' &&
                ` Scoring one video with publik API costs ${videoCostLine(Date.now())} of publik balance. The other steps run on this computer and cost nothing.`}
            </p>
          )}
          {lowBalance && !running && (
            <section className="publik-banner low-balance">
              <span className="led led-half" />
              <div>
                <strong>Your publik balance is {dollars(lowBalance.balance_micros ?? 0)}.</strong>{' '}
                Scoring this video (the JUDGE step) costs {videoCostLine(Date.now())}, and each AI call
                holds up to {holdLine(Date.now())} more while it works, so a run needs about{' '}
                {runNeedsLine(Date.now())}. The steps before JUDGE run on this computer and cost
                nothing, but the run stops at JUDGE until you add credit, start a plan (each plan starts
                with a 7-day free trial; a card is needed) or use your own key.
                <div className="publik-actions">
                  <button className="btn-primary" onClick={() => openUrl(lowBalance.top_up_url)}>
                    Add credit
                  </button>
                  {lowBalance.plans_url && (
                    <button className="btn-secondary" onClick={() => openUrl(lowBalance.plans_url!)}>
                      See plans and the free trial
                    </button>
                  )}
                  <button className="btn-secondary" onClick={() => setShowKey(true)}>
                    Use my own key
                  </button>
                  <button
                    className="btn-ghost"
                    onClick={() => {
                      setLowBalance(null)
                      onRun(source.trim(), llm, captions)
                    }}
                  >
                    Start anyway
                  </button>
                  <button className="btn-ghost" onClick={() => setLowBalance(null)}>
                    Cancel
                  </button>
                </div>
              </div>
            </section>
          )}
          <div className="run-options">
            <div className="opt-group">
              <span className="opt-label">brain</span>
              {BRAINS.map(([mode, label]) => (
                <button
                  key={mode}
                  className={`opt ${llm === mode ? 'opt-on' : ''}`}
                  onClick={() => {
                    pickedBrain.current = true
                    setLlm(mode)
                    setLowBalance(null)
                  }}
                  disabled={running}
                >
                  {label}
                </button>
              ))}
            </div>
            {brainHint && !running && (
              <p className="input-notice mono">
                {brainHint}{' '}
                <button className="btn-link" onClick={() => setShowKey(true)}>
                  open brain &amp; keys →
                </button>
              </p>
            )}
            <div className="opt-group">
              <span className="opt-label">captions</span>
              {CAPTION_PRESETS.map((preset) => (
                <button
                  key={preset}
                  className={`opt ${captions === preset ? 'opt-on' : ''}`}
                  onClick={() => setCaptions(preset)}
                  disabled={running}
                >
                  {preset}
                </button>
              ))}
            </div>
          </div>
        </section>

        {stop && !running && (
          <section className="error-block" ref={errorRef} role="alert">
            <span className="led led-err" />
            <div className="error-body">
              <strong>{stop.title}</strong>
              <p>{stop.advice}</p>
              <div className="publik-actions">
                {stop.kind !== 'file' && stop.kind !== 'audio' && (
                  <button className="btn-primary" onClick={() => onRetry(llm)} disabled={!!brainHint}>
                    Try again
                  </button>
                )}
                {stop.kind === 'credit' && topUp && (
                  <button className="btn-secondary" onClick={() => openUrl(topUp)}>
                    Add credit
                  </button>
                )}
                {(stop.kind === 'credit' || stop.kind === 'signin') && (
                  <button className="btn-secondary" onClick={() => setShowKey(true)}>
                    Open brain &amp; keys
                  </button>
                )}
                <button className="btn-ghost" onClick={() => setShowDetail((v) => !v)}>
                  {showDetail ? 'Hide details' : 'Show details'}
                </button>
              </div>
              {showDetail && <pre className="error-detail mono">{stop.detail}</pre>}
            </div>
          </section>
        )}

        {running && startedAt && (
          <p className="run-estimate mono">
            Running for {fmtElapsed(now - startedAt)}.{' '}
            {videoSec ? runTimeLine(videoSec) : jobs.some((j) => j.rendered) ? PER_MINUTE_NOTE : FIRST_RUN_NOTE} You
            can use other apps meanwhile.{' '}
            <button className="btn-ghost" onClick={onCancel}>
              Cancel
            </button>
          </p>
        )}

        {(running || Object.keys(stages).length > 0) && (
          <section className="deck">
            {STAGE_ORDER.filter((s) => stages[s] || running).map((name, i) => {
              const st = stages[name]
              const failed = !running && !!error && name === (failedStage ?? live)
              const state = failed ? 'failed' : !st ? 'idle' : st.fraction >= 1 ? 'done' : 'live'
              const moving = state === 'live' && running
              return (
                <div className={`deck-row ${state}`} key={name} style={{ animationDelay: `${i * 40}ms` }}>
                  <span className="deck-name mono">{STAGE_LABELS[name] ?? name.toUpperCase()}</span>
                  <div className="deck-bar">
                    <div
                      className={`deck-fill ${moving && st.fraction < 0 ? 'indeterminate' : ''}`}
                      style={st && st.fraction >= 0 ? { width: `${Math.min(100, st.fraction * 100)}%` } : undefined}
                    />
                  </div>
                  <span className="deck-msg">
                    {state === 'idle'
                      ? 'waiting'
                      : state === 'failed'
                        ? 'stopped here'
                        : state === 'live' && !running
                          ? 'stopped'
                          : (st?.message ?? '')}
                    {moving && st.fraction >= 0 ? ` · ${Math.floor(st.fraction * 100)}%` : ''}
                  </span>
                </div>
              )
            })}
          </section>
        )}

        {needsCredit && (
          <section className="publik-banner">
            <span className="led led-half" />
            <div>
              <strong>publik API needs more balance.</strong>{' '}
              {lastCall?.message ?? 'Your publik balance is used up.'}
              <div className="publik-actions">
                {topUp && (
                  <button className="btn-secondary publik-link" onClick={() => openUrl(topUp)}>
                    Add credit
                  </button>
                )}
                <button className="btn-ghost" onClick={() => setShowKey(true)}>
                  Use my own key instead
                </button>
              </div>
            </div>
          </section>
        )}
      </main>
    </div>
  )
}
