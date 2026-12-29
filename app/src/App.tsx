import { useCallback, useEffect, useRef, useState } from 'react'
import { listen } from '@tauri-apps/api/event'
import { invoke } from '@tauri-apps/api/core'
import { ask, message } from '@tauri-apps/plugin-dialog'
import { api } from './api'
import { noteError, opened } from './report'
import { explainStop, liveStage, splitStage } from './runhelp'
import type { JobResults, JobSummary, PipelineEvent, SetupState } from './types'
import Onboarding from './components/Onboarding'
import Studio from './components/Studio'
import Review from './components/Review'
import Loop from './components/Loop'
import './styles.css'

type View = 'boot' | 'onboarding' | 'studio' | 'review' | 'loop'

const showError = (what: string, err: unknown) => {
  noteError(what, err)
  return message(String(err), { kind: 'error' })
}

export default function App() {
  const [view, setView] = useState<View>('boot')
  const [setup, setSetup] = useState<SetupState | null>(null)
  const [jobs, setJobs] = useState<JobSummary[]>([])
  const [activeJob, setActiveJob] = useState<string | null>(null)
  const [results, setResults] = useState<JobResults | null>(null)
  const [stages, setStages] = useState<Record<string, { fraction: number; message: string }>>({})
  const [running, setRunning] = useState(false)
  const [runError, setRunError] = useState<string | null>(null)
  const [failedStage, setFailedStage] = useState<string | null>(null)
  const [startedAt, setStartedAt] = useState<number | null>(null)
  const [videoSec, setVideoSec] = useState<number | null>(null)
  // A restyle from the clip view: its caption style, and the clip to show again after it.
  const [restyle, setRestyle] = useState<{ captions: string; clip: number } | null>(null)
  const [reviewClip, setReviewClip] = useState(0)
  // Quit (or the window's close button) while a run works: the Rust side asks this page.
  const [askQuit, setAskQuit] = useState(false)
  const [cancelling, setCancelling] = useState(false)
  // The last CUT IT, for Try again when the run stopped before it had a job.
  const lastRun = useRef<{ source: string; llm: string; captions: string } | null>(null)
  const unlistenRef = useRef<(() => void) | null>(null)
  const activeJobRef = useRef<string | null>(null)
  activeJobRef.current = activeJob
  const runningRef = useRef(running)
  runningRef.current = running
  const stagesRef = useRef(stages)
  stagesRef.current = stages
  const videoSecRef = useRef(videoSec)
  videoSecRef.current = videoSec

  // The step "Found a bug? Have an idea?", one time, for a person who had the app before the last page of the
  // first pages had it. It waits for the studio with no run and no dialog of the app.
  const quiet = useRef(false)
  quiet.current = view === 'studio' && !running && !cancelling && !askQuit
  useEffect(
    () => PublikReport.step({ ready: () => quiet.current && document.hasFocus() && !document.querySelector('.modal-scrim') }),
    []
  )

  const refreshJobs = useCallback(() => {
    api.listJobs().then(setJobs).catch(() => setJobs([]))
  }, [])

  useEffect(() => {
    api.setupState().then((s) => {
      setSetup(s)
      setView(s.onboarded ? 'studio' : 'onboarding')
    })
    refreshJobs()
  }, [refreshJobs])

  // For "Report a Bug": the pages that were open, and why a run stopped.
  useEffect(() => {
    if (view !== 'boot' && view !== 'review') opened(view) // the review names its own two pages
  }, [view])
  useEffect(() => {
    if (runError) noteError(explainStop(runError, failedStage).title, runError)
  }, [runError, failedStage])

  // Instagram loop: opportunistic sync on launch + hourly while open
  // (decision #12 — no background process, the app's own uptime is the
  // schedule). Fire-and-forget; the Loop screen re-reads on entry.
  useEffect(() => {
    const kick = () => {
      api
        .igStatus()
        .then((s) => (s.connected ? api.igSync() : null))
        .catch(() => null)
    }
    kick()
    const timer = window.setInterval(kick, 60 * 60 * 1000)
    return () => window.clearInterval(timer)
  }, [])

  useEffect(() => {
    let disposed = false
    let unQuit: (() => void) | null = null
    listen('confirm-quit', () => setAskQuit(true)).then((un) => {
      if (disposed) un()
      else unQuit = un
    })
    listen<PipelineEvent>('pipeline-event', ({ payload }) => {
      // A clip edit or a starter pack download beside the run: this screen shows the run.
      if (payload.stage === 'bootstrap' || (runningRef.current && !payload.run)) return
      if (payload.event === 'job' && payload.job_id) {
        setActiveJob(payload.job_id)
        setResults(null)
        refreshJobs()
      } else if (payload.event === 'progress' && payload.stage) {
        setStages((prev) => ({
          ...prev,
          [payload.stage!]: {
            fraction: payload.fraction ?? -1,
            message: payload.message ?? ''
          }
        }))
        // After INGEST the video's length is known: the time estimate uses it.
        if (payload.stage !== 'ingest' && videoSecRef.current == null && activeJobRef.current) {
          videoSecRef.current = 0
          api
            .jobResults(activeJobRef.current)
            .then((r) => setVideoSec(r.ingest?.probe?.duration_sec || null))
            .catch(() => setVideoSec(null))
        }
      } else if (payload.event === 'result') {
        setRunning(false)
        refreshJobs()
        if (payload.ok && activeJobRef.current) {
          api.jobResults(activeJobRef.current).then((r) => {
            setResults(r)
            setView('review')
          })
        } else if (!payload.ok) {
          const error = String(payload.error ?? 'The run stopped.')
          setFailedStage(splitStage(error)[0] ?? liveStage(stagesRef.current))
          setRunError(error)
        }
      } else if (payload.event === 'exited') {
        setRunning(false)
        refreshJobs()
        setFailedStage(liveStage(stagesRef.current))
        setRunError('The work stopped unexpectedly (the pipeline process ended with no result).')
      }
    }).then((un) => {
      if (disposed) un()
      else unlistenRef.current = un
    })
    return () => {
      disposed = true
      unlistenRef.current?.()
      unQuit?.()
    }
  }, [refreshJobs])

  // run_job/resume_job refuse to start on a computer that is not linked to
  // a publik account (the Studio's link card normally stops it first): put
  // the studio back to idle and show why.
  const failStart = useCallback((err: unknown) => {
    setRunning(false)
    setFailedStage(null)
    setRunError(String(err))
  }, [])

  /** Clear the deck and start the clock for a new run or a resume. */
  const beginRun = useCallback((jobId: string | null) => {
    setRunning(true)
    setRunError(null)
    setFailedStage(null)
    setStages({})
    setResults(null)
    setActiveJob(jobId)
    setVideoSec(null)
    videoSecRef.current = null
    setStartedAt(Date.now())
  }, [])

  const resume = useCallback(
    (id: string, llm?: string, captions?: string, camera?: string) => {
      beginRun(id)
      api.resumeJob(id, llm, captions, camera).catch(failStart)
    },
    [beginRun, failStart]
  )

  const startRun = useCallback(
    async (source: string, llm: string, captions: string) => {
      lastRun.current = { source, llm, captions }
      setRestyle(null)
      // CUT IT on a video whose run did not finish continues that run: the
      // finished steps are reused (blind test: each try redid all the work
      // and added one more identical session row).
      const unfinished = jobs.find((j) => !j.rendered && j.source === source)
      if (unfinished) {
        resume(unfinished.id, llm, captions)
        return
      }
      beginRun(null)
      await api.runJob(source, llm, captions).catch(failStart)
    },
    [jobs, beginRun, resume, failStart]
  )

  /** Try again after a stop: continue the same job from its last finished step. */
  const retry = useCallback(
    (llm: string) => {
      const id = activeJobRef.current
      if (id) resume(id, llm)
      else if (lastRun.current) startRun(lastRun.current.source, llm, lastRun.current.captions)
    },
    [resume, startRun]
  )

  const idle = useCallback(() => {
    setRunning(false)
    setRunError(null)
    setStages({})
    setActiveJob(null)
    setRestyle(null)
  }, [])

  /** Cancel: idle again only when the run is really gone. Its session stays in SESSIONS. */
  const cancelRun = useCallback(async () => {
    setCancelling(true)
    await api.cancelRun().then(idle, (err) => showError('Cancel failed', err))
    setCancelling(false)
    refreshJobs()
  }, [idle, refreshJobs])

  const deleteJob = useCallback(
    async (job: JobSummary) => {
      const working = running && job.id === activeJob
      const yes = await ask(
        `${working ? 'This stops the run and removes' : 'This removes'} the session, its working files and any ` +
          'finished clips in it. Your original video and the clips you saved to Downloads stay.',
        { title: `Delete "${job.title ?? job.id}"?`, kind: 'warning', okLabel: 'Delete', cancelLabel: 'Keep' }
      )
      if (!yes) return
      setCancelling(working)
      await api.deleteJob(job.id).then(
        () => {
          if (job.id !== activeJobRef.current) return
          idle()
          setView('studio')
        },
        (err) => showError('Delete failed', err)
      )
      setCancelling(false)
      refreshJobs()
    },
    [running, activeJob, idle, refreshJobs]
  )

  const openJob = useCallback(async (jobId: string) => {
    const r = await api.jobResults(jobId)
    setActiveJob(jobId)
    setResults(r)
    setReviewClip(0)
    if (r.render?.outputs?.length) setView('review')
  }, [])

  const quitDialog = askQuit && (
    <div className="modal-scrim quit-scrim" role="dialog" aria-modal="true">
      <div className="modal quit-modal">
        <h3>A run is working. Quit anyway?</h3>
        <p>
          If you quit now, the run stops. The finished steps are kept: open the session in
          SESSIONS later and it continues from the last finished step.
        </p>
        <div className="publik-actions">
          <button className="btn-primary" onClick={() => setAskQuit(false)}>
            Keep working
          </button>
          <button className="btn-ghost" onClick={() => invoke('quit_now')}>
            Quit and stop the run
          </button>
        </div>
      </div>
    </div>
  )

  if (view === 'boot') return <div className="boot" />

  if (view === 'onboarding' && setup) {
    return (
      <Onboarding
        onDone={() => {
          api.markOnboarded()
          setSetup({ ...setup, onboarded: true })
          setView('studio')
        }}
      />
    )
  }

  if (view === 'loop') {
    return (
      <>
        <Loop onBack={() => setView('studio')} />
        {quitDialog}
      </>
    )
  }

  if (view === 'review' && results) {
    return (
      <>
        <Review
          results={results}
          initialSelected={reviewClip}
          onBack={() => {
            setView('studio')
            refreshJobs()
          }}
          onRestyle={(captions, camera, selected) => {
            setRestyle({ captions, clip: selected })
            setReviewClip(selected)
            resume(results.job_id, undefined, captions, camera)
            setView('studio')
          }}
        />
        {quitDialog}
      </>
    )
  }

  return (
    <>
      <Studio
        jobs={jobs}
        running={running}
        cancelling={cancelling}
        activeJob={activeJob}
        stages={stages}
        error={runError}
        failedStage={failedStage}
        startedAt={startedAt}
        videoSec={videoSec}
        captionsInUse={restyle?.captions ?? null}
        onRun={startRun}
        onRetry={retry}
        onCancel={cancelRun}
        onDelete={deleteJob}
        onOpenLoop={() => setView('loop')}
        onOpenJob={openJob}
        onResume={(id, llm) => resume(id, llm)}
      />
      {quitDialog}
    </>
  )
}
