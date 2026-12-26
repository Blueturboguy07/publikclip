import { StrictMode, useCallback, useMemo, useState } from 'react'
import { createRoot } from 'react-dom/client'
import Studio from '../components/Studio'
import Review from '../components/Review'
import Clips from '../components/Clips'
import { clean, toDesk } from '../desk/model'
import type { Post } from '../desk/model'
import type { DeskFeed } from '../desk/useDesk'
import type { Market } from '../desk/useMarket'
import type { Go, Screen } from '../desk/ui'
import { getMockDeskStatus, getMockJobResults, MOCK_JOBS } from './mock'
import type { JobSummary } from '../types'
import '../styles.css'
import '../desk/desk.css'
import './editor.css'

type PreviewView = 'studio' | 'editor' | 'clips'

function getInitialView(): PreviewView {
  const v = new URLSearchParams(window.location.search).get('view')
  if (v === 'studio' || v === 'clips' || v === 'editor') return v
  return 'editor'
}

function EditorPreviewApp() {
  const [view, setView] = useState<PreviewView>(getInitialView)
  const [jobs, setJobs] = useState<JobSummary[]>(MOCK_JOBS)
  const [running, setRunning] = useState(false)
  const [stages, setStages] = useState<Record<string, { fraction: number; message: string }>>({})
  const [runError, setRunError] = useState<string | null>(null)
  const [activeJobId, setActiveJobId] = useState('mock_job_01')
  const [initialClip, setInitialClip] = useState<number | null>(0)
  const [activeClipId, setActiveClipId] = useState<string | null>(() => new URLSearchParams(window.location.search).get('clipId'))
  const [deskVersion, setDeskVersion] = useState(0)

  const results = useMemo(() => getMockJobResults(activeJobId), [activeJobId])

  const now = useMemo(() => {
    void deskVersion
    return Date.now()
  }, [deskVersion])

  const rawStatus = useMemo(() => {
    void deskVersion
    return getMockDeskStatus()
  }, [deskVersion])

  const status = useMemo(() => clean(rawStatus), [rawStatus])
  const desk = useMemo(() => toDesk(rawStatus, now, 'ok'), [rawStatus, now])

  const readDesk = useCallback(() => {
    setDeskVersion((v) => v + 1)
  }, [])

  const feed: DeskFeed = {
    status,
    desk,
    phase: 'ok',
    reading: false,
    problem: null,
    read: readDesk,
    now,
    readable: true
  }

  const noopAsync = async () => {}
  const market = {
    availability: null,
    connections: [],
    connected: new Set<string>(),
    campaigns: null,
    list: null,
    earnings: null,
    connecting: null,
    busy: null,
    error: null,
    notice: null,
    loaded: {},
    load: () => {},
    sync: noopAsync,
    scout: noopAsync,
    connect: noopAsync,
    disconnect: noopAsync,
    researchRun: noopAsync,
    dismiss: noopAsync,
    restore: noopAsync,
    submitUrl: async () => false,
    readConnections: noopAsync,
    readCampaigns: noopAsync,
    readList: noopAsync,
    readEarnings: noopAsync
  } as unknown as Market

  const go: Go = (screen: Screen) => {
    if (screen === 'clips') setView('clips')
    else if (screen === 'studio') setView('studio')
    else setView('clips')
  }

  const startMockJob = (source: string) => {
    setRunning(true)
    setRunError(null)
    setStages({
      ingest: { fraction: 1, message: `Loaded ${source}` },
      asr: { fraction: 1, message: '24 words transcribed' },
      score: { fraction: 0.65, message: 'Scoring candidate moments...' }
    })
    setTimeout(() => {
      setStages({
        ingest: { fraction: 1, message: 'Done' },
        asr: { fraction: 1, message: 'Done' },
        diarize: { fraction: 1, message: 'Done' },
        events: { fraction: 1, message: 'Done' },
        candidates: { fraction: 1, message: 'Done' },
        score: { fraction: 1, message: 'Done' },
        camera: { fraction: 1, message: 'Done' },
        render: { fraction: 1, message: 'Rendered 2 clips' }
      })
      const newId = `mock_job_${Date.now().toString(36)}`
      setJobs((prev) => [{ id: newId, title: source, ingested: true, rendered: true }, ...prev])
      setRunning(false)
      setActiveJobId(newId)
      setInitialClip(0)
      setView('editor')
    }, 550)
  }

  const canEdit = (post: Pick<Post, 'job'> & { editable?: boolean | null }) =>
    post.editable !== false && Boolean(post.job)
  const onEdit = (post: Pick<Post, 'job'> & { clipId?: string | null }) => {
    if (!post.job) return
    setActiveJobId(post.job.id)
    setInitialClip(post.job.clip)
    setActiveClipId(post.clipId ?? null)
    setView('editor')
  }

  if (view === 'studio') {
    return (
      <Studio
        jobs={jobs}
        running={running}
        stages={stages}
        error={runError}
        onRun={(source) => startMockJob(source)}
        go={go}
        showHome={true}
        onOpenJob={(id) => {
          setActiveJobId(id)
          setInitialClip(0)
          setActiveClipId(null)
          setView('editor')
        }}
        onResume={(id) => startMockJob(`Resumed ${id}`)}
      />
    )
  }

  if (view === 'clips') {
    return (
      <Clips
        feed={feed}
        market={market}
        go={go}
        campaign={null}
        canEdit={canEdit}
        onEdit={onEdit}
      />
    )
  }

  return (
    <Review
      results={results}
      clip={initialClip}
      clipId={activeClipId}
      backTo="studio"
      onBack={() => setView('studio')}
      onRestyle={() => setView('studio')}
    />
  )
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <EditorPreviewApp />
  </StrictMode>
)
