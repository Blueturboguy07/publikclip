import { Component, useCallback, useEffect, useRef, useState, type ErrorInfo, type ReactNode } from 'react'
import { listen } from '@tauri-apps/api/event'
import { invoke } from '@tauri-apps/api/core'
import { ask, message } from '@tauri-apps/plugin-dialog'
import { api } from './api'
import { noteError, opened } from './report'
import { explainStop, jobName, liveStage, splitStage } from './runhelp'
import type { JobResults, JobSummary, MarketplaceClipResult, PipelineEvent, ResearchQueueResult, SetupState, StageProgress } from './types'
import Onboarding from './components/Onboarding'
import Home from './components/Home'
import AiChat from './aiChat/AiChat'
import { noAnswer } from './aiChat/actions'
import { subscribeOpenAiChat } from './aiChat/open'
import Studio from './components/Studio'
import Review from './components/Review'
import Clips from './components/Clips'
import Appeals from './components/Appeals'
import Campaigns from './components/Campaigns'
import Research from './components/Research'
import { SettingsSheetHost } from './components/SettingsSheet'
import { subscribeOpenChatSetup } from './components/settingsStore'
import ChatSetup from './chat/ChatSetup'
import type { Post } from './desk/model'
import { TopBar } from './desk/ui'
import type { Go, Screen } from './desk/ui'

class ScreenErrorBoundary extends Component<
  { screen: Screen; go: (s: Screen) => void; children: ReactNode },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null }
  static getDerivedStateFromError(error: Error) {
    return { error }
  }
  componentDidCatch(error: Error, _info: ErrorInfo) {
    noteError('Screen error', error.message || String(error))
  }
  componentDidUpdate(prevProps: { screen: Screen }) {
    if (prevProps.screen !== this.props.screen && this.state.error) {
      this.setState({ error: null })
    }
  }
  render() {
    if (!this.state.error) return this.props.children
    return (
      <div className="dk">
        <TopBar here={this.props.screen} go={this.props.go}>{null}</TopBar>
        <main className="dk-void" role="alert">
          <h1>Something went wrong</h1>
          <p>This screen ran into an error and could not be shown.</p>
          <div>
            <button type="button" className="dk-btn dk-btn-main" onClick={() => this.setState({ error: null })}>
              Try again
            </button>
            <button
              type="button"
              className="dk-btn"
              onClick={() => {
                this.setState({ error: null })
                this.props.go('home')
              }}
            >
              Home
            </button>
          </div>
        </main>
      </div>
    )
  }
}
import { useDesk, wasReadable } from './desk/useDesk'
import { useMarket } from './desk/useMarket'
import './styles.css'

type View = 'boot' | 'onboarding' | 'chat-setup' | 'chat' | 'review' | Screen

const showError = (what: string, err: unknown) => {
  noteError(what, err)
  return message(String(err), { kind: 'error' })
}

export default function App() {
  const [view, setView] = useState<View>('boot')
  /** what a screen was opened for: a campaign's title */
  const [find, setFind] = useState<string | null>(null)
  /** where the review was opened from, and on which clip */
  const [reviewFrom, setReviewFrom] = useState<{ screen: Screen; clip: number | null; clipId?: string | null }>({ screen: 'studio', clip: null, clipId: null })
  const feed = useDesk()
  const market = useMarket()
  const [openPlatformsSignal, setOpenPlatformsSignal] = useState(0)
  const [chatReturnTo, setChatReturnTo] = useState<'onboarding' | 'home'>('home')
  const [setup, setSetup] = useState<SetupState | null>(null)
  const viewRef = useRef<View>(view)
  viewRef.current = view
  useEffect(() => subscribeOpenChatSetup(() => {
    setChatReturnTo(viewRef.current === 'onboarding' ? 'onboarding' : 'home')
    setView('chat-setup')
  }), [])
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
  // Quit (or the window's close button) while a run or the local posting bot works: the Rust side asks this page once.
  const [quitContext, setQuitContext] = useState<{ run: boolean; bot: boolean } | null>(null)
  const [cancelling, setCancelling] = useState(false)
  // The last CUT IT, for Try again when the run stopped before it had a job.
  const lastRun = useRef<{ source: string; llm: string; captions: string; profile: string } | null>(null)
  const unlistenRef = useRef<(() => void) | null>(null)
  const activeJobRef = useRef<string | null>(null)
  // The research suggestion whose app job is running; marked used when that job succeeds.
  const researchJobRef = useRef<string | null>(null)
  activeJobRef.current = activeJob
  const runningRef = useRef(running)
  runningRef.current = running
  const stagesRef = useRef(stages)
  stagesRef.current = stages
  const videoSecRef = useRef(videoSec)
  videoSecRef.current = videoSec

  // The step "Found a bug? Have an idea?", one time for each install. The first screen is one page here, so the
  // step comes after it: it waits for Home or the studio with no run and no dialog of the app.
  const quiet = useRef(false)
  quiet.current = (view === 'home' || view === 'studio') && !running && !cancelling && !quitContext
  useEffect(
    () => PublikReport.step({ ready: () => quiet.current && document.hasFocus() && 
      !document.querySelector('.modal-scrim, dialog[open], [role="dialog"], [role="alertdialog"]') }),
    []
  )

  const refreshJobs = useCallback(() => {
    api.listJobs().then(setJobs).catch(() => setJobs([]))
  }, [])

  const go = useCallback<Go>((to, what) => {
    setFind(what ?? null)
    setView(to)
  }, [])

  // CHAT-1: the chat is one key or one button away
  useEffect(() => {
    const show = () => setView((v) => (v === 'boot' || v === 'onboarding' || v === 'chat-setup' ? v : 'chat'))
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === 'j') {
        e.preventDefault()
        show()
      }
    }
    window.addEventListener('keydown', onKey)
    const off = subscribeOpenAiChat(show)
    return () => {
      window.removeEventListener('keydown', onKey)
      off()
    }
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

  // For "Report a Bug": the pages that were open, and why a run stopped.
  useEffect(() => {
    if (view !== 'boot' && view !== 'review') opened(view) // the review names its own two pages
  }, [view])
  useEffect(() => {
    if (runError) noteError(explainStop(runError, failedStage).title, runError)
  }, [runError, failedStage])

  // Instagram loop: opportunistic sync on launch + hourly while open
  // (decision #12 - no background process, the app's own uptime is the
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
    listen<{ run?: boolean; bot?: boolean } | null>('confirm-quit', ({ payload }) =>
      setQuitContext({
        run: payload?.run ?? true,
        bot: payload?.bot ?? false
      })
    ).then((un) => {
      if (disposed) un()
      else unQuit = un
    })
    listen<PipelineEvent>('pipeline-event', ({ payload }) => {
      // A clip edit or a starter pack download beside the run: this screen shows the run.
      if (payload.stage === 'bootstrap' || payload.run === false) return
      if (payload.event === 'job' && payload.job_id) {
        activeJobRef.current = payload.job_id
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
    runningRef.current = true
    activeJobRef.current = jobId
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
      if (runningRef.current) return
      beginRun(id)
      api.resumeJob(id, llm, captions, camera).catch(failStart)
    },
    [beginRun, failStart]
  )

  const startRun = useCallback(
    async (source: string, llm: string, captions: string, profile = 'autoclip') => {
      if (runningRef.current) return
      lastRun.current = { source, llm, captions, profile }
      setRestyle(null)
      // CUT IT on a video whose run did not finish continues that run: the
      // finished steps are reused (blind test: each try redid all the work
      // and added one more identical session row).
      const unfinished = jobs.find((j) => !j.rendered && j.source === source)
      if (unfinished) {
        resume(unfinished.id, llm, captions || undefined)
        return
      }
      beginRun(null)
      await api.runJob(source, llm, captions || undefined, profile).catch(failStart)
    },
    [jobs, beginRun, resume, failStart]
  )

  /** Try again after a stop: continue the same job from its last finished step. */
  const retry = useCallback(
    (llm: string) => {
      const id = activeJobRef.current
      if (id) resume(id, llm)
      else if (lastRun.current) {
        startRun(lastRun.current.source, llm, lastRun.current.captions, lastRun.current.profile)
      }
    },
    [resume, startRun]
  )

  const idle = useCallback(() => {
    setRunning(false)
    setRunError(null)
    setStages({})
    setActiveJob(null)
    setRestyle(null)
    researchJobRef.current = null
  }, [])

  /** Cancel: idle again only when the run is really gone. Its session stays in Recent jobs. */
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
        `${working ? 'Stops this run and deletes' : 'Deletes'} this session and finished clips. ` +
          'Original video, Downloads, and queued posts stay.',
        { title: `Delete "${jobName(job)}"?`, kind: 'warning', okLabel: 'Delete', cancelLabel: 'Keep' }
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
        if (r.ok && !noAnswer(r)) {
          setView('studio')
        } else {
          failStart(r.reason || r.message || r.error || 'Clipping could not start.')
        }
        return r
      } catch (err) {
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

  const quitDialog = quitContext && (
    <div className="modal-scrim quit-scrim" role="dialog" aria-modal="true">
      <div className="modal quit-modal">
        <h3>
          {quitContext.run && quitContext.bot
            ? 'A run and the posting bot are working. Quit anyway?'
            : quitContext.bot
              ? 'The posting bot is running. Quit anyway?'
              : 'A run is working. Quit anyway?'}
        </h3>
        <p>
          {quitContext.run && quitContext.bot
            ? 'Stops this run (progress stays in Recent). Keep the bot running or stop both?'
            : quitContext.bot
              ? 'Leave the posting bot running, or stop it too?'
              : 'Stops this run now. Progress is saved; resume anytime from Recent.'}
        </p>
        <div className="publik-actions">
          <button className="btn-primary" onClick={() => setQuitContext(null)}>
            {quitContext.run ? 'Keep working' : 'Keep open'}
          </button>
          {quitContext.bot ? (
            <>
              <button className="btn-ghost" onClick={() => invoke('quit_now', { stopBot: false })}>
                Quit, keep bot running
              </button>
              <button className="btn-ghost" onClick={() => invoke('quit_now', { stopBot: true })}>
                {quitContext.run ? 'Quit and stop both' : 'Quit and stop the bot'}
              </button>
            </>
          ) : (
            <button className="btn-ghost" onClick={() => invoke('quit_now', { stopBot: false })}>
              Quit and stop the run
            </button>
          )}
        </div>
      </div>
    </div>
  )

  const boundaryScreen: Screen =
    view === 'home' || view === 'clips' || view === 'appeals' || view === 'campaigns' || view === 'research'
      ? view
      : 'studio'

  const withQuit = (screen: ReactNode) => (
    <>
      <ScreenErrorBoundary screen={boundaryScreen} go={go}>
        {screen}
      </ScreenErrorBoundary>
      <SettingsSheetHost feed={feed} />
      {quitDialog}
    </>
  )

  if (view === 'boot') return <div className="boot" />

  if (view === 'chat-setup') {
    return withQuit(
      <ChatSetup
        onDone={(dest) => {
          api.markOnboarded()
          if (setup) setSetup({ ...setup, onboarded: true })
          setView(dest ?? 'home')
        }}
        onBack={() => setView(chatReturnTo)}
        backLabel={chatReturnTo === 'onboarding' ? 'Back to setup' : 'Back to Home'}
      />
    )
  }

  if (view === 'onboarding' && setup) {
    return withQuit(
      <Onboarding
        onDone={(dest) => {
          api.markOnboarded()
          setSetup({ ...setup, onboarded: true })
          setView(dest ?? 'studio')
        }}
        onStartVideo={(source, llm) => {
          api.markOnboarded()
          setSetup({ ...setup, onboarded: true })
          setView('studio')
          void startRun(source, llm, '', 'autoclip')
        }}
        onOpenChat={() => {
          setChatReturnTo('onboarding')
          setView('chat-setup')
        }}
      />
    )
  }

  if (view === 'chat') return withQuit(<AiChat feed={feed} market={market} go={go} onClipCampaign={clipCampaign} />)

  if (view === 'home') {
    return withQuit(
      <Home
        feed={feed}
        market={market}
        go={go}
        onOpenPlatforms={() => {
          setOpenPlatformsSignal((n) => n + 1)
          go('campaigns')
        }}
        canEdit={canEdit}
        onEdit={editFrom('home')}
      />
    )
  }
  if (view === 'clips') {
    return withQuit(<Clips feed={feed} market={market} go={go} campaign={find} canEdit={canEdit} onEdit={editFrom('clips')} />)
  }
  if (view === 'appeals') {
    return withQuit(<Appeals feed={feed} go={go} find={find} />)
  }
  if (view === 'campaigns') {
    return withQuit(
      <Campaigns
        feed={feed}
        market={market}
        go={go}
        find={find}
        openPlatformsSignal={openPlatformsSignal}
        onClipCampaign={clipCampaign}
      />
    )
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
        <SettingsSheetHost feed={feed} />
        {quitDialog}
      </>
    )
  }

  return (
    <>
      <Studio
        feed={feed}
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
        onChooseReplacement={() => {
          setRunError(null)
          setFailedStage(null)
          setStages({})
        }}
        onCancel={cancelRun}
        onDelete={deleteJob}
        go={go}
        showHome={feed.readable || feed.errorCode === 'no_accounts'}
        onOpenJob={(id) => openJob(id)}
        onResume={(id, llm) => resume(id, llm)}
      />
      <SettingsSheetHost feed={feed} />
      {quitDialog}
    </>
  )
}
