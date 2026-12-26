import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { listen } from '@tauri-apps/api/event'
import { invoke } from '@tauri-apps/api/core'
import { api } from './api'
import { liveStage, splitStage } from './runhelp'
import type { JobResults, JobSummary, MarketplaceClipResult, PipelineEvent, ResearchQueueResult, SetupState, StageProgress } from './types'
import Onboarding from './components/Onboarding'
import Home from './components/Home'
import Studio from './components/Studio'
import Review from './components/Review'
import Clips from './components/Clips'
import Campaigns from './components/Campaigns'
import Research from './components/Research'
import type { Post } from './desk/model'
import type { Go, Screen } from './desk/ui'
import { useDesk, wasReadable } from './desk/useDesk'
import { useMarket } from './desk/useMarket'
import './styles.css'

type View = 'boot' | 'onboarding' | 'review' | Screen

export default function App() {
  const [view, setView] = useState<View>('boot')
  /** what a screen was opened for: a campaign's title */
  const [find, setFind] = useState<string | null>(null)
  /** where the review was opened from, and on which clip */
  const [reviewFrom, setReviewFrom] = useState<{ screen: Screen; clip: number | null; clipId?: string | null }>({ screen: 'studio', clip: null, clipId: null })
  const feed = useDesk()
  const market = useMarket()
  const [setup, setSetup] = useState<SetupState | null>(null)
  const [jobs, setJobs] = useState<JobSummary[]>([])
  const [activeJob, setActiveJob] = useState<string | null>(null)
  const [results, setResults] = useState<JobResults | null>(null)
  const [stages, setStages] = useState<Record<string, StageProgress>>({})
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
  // The research suggestion whose app job is running; marked used when that job succeeds.
  const researchJobRef = useRef<string | null>(null)
  activeJobRef.current = activeJob
  const stagesRef = useRef(stages)
  stagesRef.current = stages
  const videoSecRef = useRef(videoSec)
  videoSecRef.current = videoSec

  const refreshJobs = useCallback(() => {
    api.listJobs().then(setJobs).catch(() => setJobs([]))
  }, [])

  const go = useCallback<Go>((to, what) => {
    setFind(what ?? null)
    setView(to)
  }, [])

  useEffect(() => {
    // BR1: Home opens first where the bot was read at least once
    const first: Screen = wasReadable() ? 'home' : 'studio'
    api
      .setupState()
      .then((s) => {
        setSetup(s)
        setView(s.onboarded ? first : 'onboarding')
      })
      .catch(() => setView(first))
    refreshJobs()
  }, [refreshJobs])

  // Instagram loop: opportunistic sync on launch + hourly while open
  // (decision #12 — no background process, the app's own uptime is the
  // schedule). Fire-and-forget; the Clips screen re-reads on entry.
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
        setStages((prev) => {
          const prior = prev[payload.stage!]
          return {
            ...prev,
            [payload.stage!]: {
              ...prior,
              fraction: payload.fraction ?? -1,
              message: payload.message ?? prior?.message ?? '',
              ...(payload.status !== undefined ? { status: String(payload.status) } : {}),
              ...(payload.step !== undefined ? { step: String(payload.step) } : {}),
              ...(payload.reason !== undefined ? { reason: String(payload.reason) } : {}),
              ...(payload.top_up_url !== undefined
                ? { top_up_url: typeof payload.top_up_url === 'string' ? payload.top_up_url : null }
                : {}),
              ...(typeof payload.has_brief === 'boolean' ? { has_brief: payload.has_brief } : {}),
              ...(typeof payload.ref_count === 'number' ? { ref_count: payload.ref_count } : {}),
              ...(typeof payload.summary === 'string' ? { summary: payload.summary } : {}),
              ...(typeof payload.http_status === 'number' ? { http_status: payload.http_status } : {})
            }
          }
        })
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
        const researchId = researchJobRef.current
        researchJobRef.current = null
        if (payload.ok && researchId) {
          api.researchMarkUsed(researchId).catch(() => undefined)
        }
        if (payload.ok && activeJobRef.current) {
          api.jobResults(activeJobRef.current).then((r) => {
            setResults(r)
            setReviewFrom({ screen: 'studio', clip: null })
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

  // Queue a research suggestion. In app mode the shell starts the clip job on
  // its source video; in loop mode nothing starts here.
  const queueResearch = useCallback(
    async (id: string): Promise<ResearchQueueResult> => {
      beginRun(null)
      try {
        const r = await api.researchQueue(id)
        if (r.ok && r.mode === 'app') {
          researchJobRef.current = id
        } else {
          setRunning(false)
        }
        return r
      } catch (err) {
        setRunning(false)
        failStart(err)
        throw err
      }
    },
    [beginRun, failStart]
  )

  const clipCampaign = useCallback(
    async (campaignId: string, captions?: string): Promise<MarketplaceClipResult> => {
      beginRun(null)
      try {
        const r = await api.marketplaceClipCampaign(campaignId, undefined, captions)
        if (r.ok) {
          setView('studio')
        } else {
          setRunning(false)
        }
        return r
      } catch (err) {
        setRunning(false)
        failStart(err)
        throw err
      }
    },
    [beginRun, failStart]
  )

  const openJob = useCallback(
    async (jobId: string, screen: Screen = 'studio', clip: number | null = null, clipId: string | null = null) => {
      const r = await api.jobResults(jobId)
      setActiveJob(jobId)
      setResults(r)
      setReviewClip(0)
      if (r.render?.outputs?.length) {
        setReviewFrom({ screen, clip, clipId })
        setView('review')
      }
    },
    []
  )

  const canEdit = (p: Pick<Post, 'job'> & { editable?: boolean | null }) =>
    p.editable !== false && jobs.some((j) => j.id === p.job?.id && j.rendered)
  const editFrom = (screen: Screen) => (p: Pick<Post, 'job'> & { clipId?: string | null }) => {
    if (p.job) openJob(p.job.id, screen, p.job.clip, p.clipId ?? null).catch(failStart)
  }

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
        onStartVideo={(source, llm) => {
          api.markOnboarded()
          setSetup({ ...setup, onboarded: true })
          setView('studio')
          void startRun(source, llm, 'classic')
        }}
      />
    )
  }

  const withQuit = (screen: ReactNode) => (
    <>
      {screen}
      {quitDialog}
    </>
  )
  if (view === 'home') return withQuit(<Home feed={feed} go={go} canEdit={canEdit} onEdit={editFrom('home')} />)
  if (view === 'clips') {
    return withQuit(<Clips feed={feed} market={market} go={go} campaign={find} canEdit={canEdit} onEdit={editFrom('clips')} />)
  }
  if (view === 'campaigns') {
    return withQuit(<Campaigns feed={feed} market={market} go={go} find={find} onClipCampaign={clipCampaign} />)
  }
  if (view === 'research') return withQuit(<Research feed={feed} market={market} go={go} onQueue={queueResearch} />)

  if (view === 'review' && results) {
    return (
      <>
        <Review
          results={results}
          clip={reviewFrom.clip}
          clipId={reviewFrom.clipId ?? null}
          initialSelected={reviewClip}
          backTo={reviewFrom.screen}
          onBack={() => {
            setView(reviewFrom.screen)
            refreshJobs()
          }}
          onRestyle={(captions, camera, selected) => {
            setRestyle({ captions, clip: selected })
            setReviewClip(selected)
            setReviewFrom({ screen: reviewFrom.screen, clip: null, clipId: null })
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
        go={go}
        showHome={feed.readable || feed.errorCode === 'no_accounts'}
        onOpenJob={(id) => openJob(id)}
        onResume={(id, llm) => resume(id, llm)}
      />
      {quitDialog}
    </>
  )
}
