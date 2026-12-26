import { useCallback, useEffect, useRef, useState } from 'react'
import { listen } from '@tauri-apps/api/event'
import { invoke } from '@tauri-apps/api/core'
import { api } from './api'
import { liveStage, splitStage } from './runhelp'
import type { JobResults, JobSummary, PipelineEvent, SetupState } from './types'
import Onboarding from './components/Onboarding'
import Studio from './components/Studio'
import Review from './components/Review'
import Loop from './components/Loop'
import './styles.css'

type View = 'boot' | 'onboarding' | 'studio' | 'review' | 'loop'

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
  // The last CUT IT, for Try again when the run stopped before it had a job.
  const lastRun = useRef<{ source: string; llm: string; captions: string } | null>(null)
  const unlistenRef = useRef<(() => void) | null>(null)
  const activeJobRef = useRef<string | null>(null)
  activeJobRef.current = activeJob
  const stagesRef = useRef(stages)
  stagesRef.current = stages
  const videoSecRef = useRef(videoSec)
  videoSecRef.current = videoSec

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
      } else if (payload.event === 'cancelled') {
        setRunning(false)
        setStages({})
        refreshJobs()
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

  const deleteJob = useCallback(
    async (id: string) => {
      await api.deleteJob(id).catch((err) => setRunError(String(err)))
      if (id === activeJobRef.current) {
        setActiveJob(null)
        setStages({})
        setRunError(null)
        lastRun.current = null
      }
      refreshJobs()
    },
    [refreshJobs]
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
    return <Loop onBack={() => setView('studio')} />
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
        activeJob={activeJob}
        stages={stages}
        error={runError}
        failedStage={failedStage}
        startedAt={startedAt}
        videoSec={videoSec}
        captionsInUse={restyle?.captions ?? null}
        onRun={startRun}
        onRetry={retry}
        onOpenLoop={() => setView('loop')}
        onOpenJob={openJob}
        onResume={(id, llm) => resume(id, llm)}
        onCancel={() => api.cancelRun()}
        onDelete={deleteJob}
      />
      {quitDialog}
    </>
  )
}
