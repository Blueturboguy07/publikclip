import { StrictMode, useCallback, useMemo, useState } from 'react'
import { createRoot } from 'react-dom/client'
import Studio from '../components/Studio'
import Review from '../components/Review'
import Campaigns from '../components/Campaigns'
import Clips from '../components/Clips'
import Home from '../components/Home'
import Onboarding from '../components/Onboarding'
import { clean, toDesk } from '../desk/model'
import type { Post } from '../desk/model'
import type { DeskFeed } from '../desk/useDesk'
import type { Market } from '../desk/useMarket'
import { PAYOUTS_VIEW, VIEWS_VIEW } from '../desk/ui'
import type { Go, Screen } from '../desk/ui'
import { READY_VIEW } from '../components/ReadyForYou'
import { getMockDeskStatus, getMockJobResults, MOCK_JOBS } from './mock'
import type { JobSummary } from '../types'
import '../styles.css'
import '../desk/desk.css'
import './editor.css'

type PreviewView = 'studio' | 'editor' | 'clips' | 'home' | 'campaigns' | 'onboarding'

function getInitialView(): PreviewView {
  const v = new URLSearchParams(window.location.search).get('view')
  if (v === 'studio' || v === 'clips' || v === 'editor' || v === 'home' || v === 'campaigns' || v === 'onboarding') return v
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

  const [openPlatformsSignal, setOpenPlatformsSignal] = useState(() => {
    try {
      return new URLSearchParams(window.location.search).get('platforms') === 'open' ? 1 : 0
    } catch {
      return 0
    }
  })
  const [linkChecks, setLinkChecks] = useState(0)
  const noopAsync = async () => {}
  const previewConnections = [
    { marketplace: 'clipster', status: 'connected' as const, detail: 'ok', last_checked_at: '2026-12-28T10:15:00+00:00', last_connected_at: '2026-12-28T10:15:00+00:00' },
    { marketplace: 'vyro', status: 'connected' as const, detail: 'ok', last_checked_at: '2026-12-28T10:15:00+00:00', last_connected_at: '2026-12-28T10:15:00+00:00' },
    { marketplace: 'contentrewards', status: 'connected' as const, detail: 'ok', last_checked_at: '2026-12-28T10:15:00+00:00', last_connected_at: '2026-12-28T10:15:00+00:00' }
  ]
  const market = {
    availability: { ok: true, available: true, version: 'preview' },
    connections: previewConnections,
    connected: new Set<string>(['clipster', 'vyro', 'contentrewards']),
    campaigns: { ok: true, campaigns: [] },
    list: null,
    earnings: {
      ok: true,
      total: 6,
      approved: 4,
      paid: 2,
      pending: 1,
      rejected: 0,
      accrued_gross_usd: 158.0,
      accrued_net_usd: 136.7,
      paid_usd: 82.0,
      claimable_usd: 106.7,
      by_marketplace: {},
      submissions: [],
      payouts: [
        {
          marketplace: 'clipster',
          label: 'Clipster',
          payout_url: 'https://www.clipster.com/earnings',
          url_confirmed: true,
          has_signin: true,
          connection_status: 'connected',
          new_clips_enabled: true,
          read: true,
          last_synced_at: new Date(Date.now() - 8 * 60_000).toISOString(),
          ready_to_claim_usd: 64.2,
          waiting_usd: 15.0,
          waiting_reason: 'review',
          waiting_until: null,
          paid_out_usd: 54.0,
          min_payout_usd: 50,
          requirement: null,
          can_claim: true,
          visible: true
        },
        {
          marketplace: 'contentrewards',
          label: 'Content Rewards',
          payout_url: 'https://contentrewards.com/c/finance',
          url_confirmed: true,
          has_signin: true,
          connection_status: 'connected',
          new_clips_enabled: false,
          read: true,
          last_synced_at: new Date(Date.now() - 15 * 60_000).toISOString(),
          ready_to_claim_usd: 42.5,
          waiting_usd: 0,
          waiting_reason: null,
          waiting_until: null,
          paid_out_usd: 28.0,
          min_payout_usd: 10,
          requirement: null,
          can_claim: true,
          visible: true
        },
        {
          marketplace: 'vyro',
          label: 'Vyro',
          payout_url: 'https://app.vyro.com/earnings',
          url_confirmed: true,
          has_signin: true,
          connection_status: 'connected',
          new_clips_enabled: true,
          read: true,
          last_synced_at: new Date(Date.now() - 22 * 60_000).toISOString(),
          ready_to_claim_usd: 4.5,
          waiting_usd: 18.0,
          waiting_reason: 'campaign_end',
          waiting_until: '2027-01-15',
          paid_out_usd: 0,
          min_payout_usd: 10,
          requirement: null,
          can_claim: false,
          visible: true
        },
        {
          marketplace: 'promotefun',
          label: 'Promote.fun',
          payout_url: 'https://www.promote.fun/payouts',
          url_confirmed: false,
          has_signin: true,
          connection_status: 'unverified',
          new_clips_enabled: false,
          read: false,
          last_synced_at: null,
          ready_to_claim_usd: null,
          waiting_usd: null,
          waiting_reason: null,
          waiting_until: null,
          paid_out_usd: null,
          min_payout_usd: null,
          requirement: null,
          can_claim: false,
          visible: true
        }
      ]
    },
    connecting: null,
    linking: null,
    claiming: null,
    linkChecks,
    payoutChecks: 0,
    scans: 0,
    busy: null,
    error: null,
    notice: null,
    loaded: { campaigns: true, earnings: true },
    setError: () => {},
    setNotice: () => {},
    load: () => {},
    act: noopAsync,
    sync: noopAsync,
    connect: noopAsync,
    linkAccount: async () => { setLinkChecks((n) => n + 1) },
    openPayouts: noopAsync,
    check: async () => { setLinkChecks((n) => n + 1) },
    disconnect: noopAsync,
    readCampaigns: noopAsync,
    readList: noopAsync,
    readEarnings: noopAsync
  } as unknown as Market

  const [clipsArg, setClipsArg] = useState<string | null>(() => {
    const t = new URLSearchParams(window.location.search).get('tab')
    return t === 'payouts' ? PAYOUTS_VIEW : t === 'views' ? VIEWS_VIEW : t === 'ready' ? READY_VIEW : null
  })
  const go: Go = (screen: Screen, arg?: string) => {
    if (screen === 'clips') {
      setClipsArg(arg ?? null)
      setView('clips')
      return
    }
    if (screen === 'studio') setView('studio')
    else if (screen === 'home') setView('home')
    else if (screen === 'campaigns') setView('campaigns')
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

  if (view === 'onboarding') {
    return (
      <Onboarding
        onDone={() => setView('home')}
        onStartVideo={(source) => startMockJob(source)}
      />
    )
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

  if (view === 'home') {
    return (
      <Home
        feed={feed}
        market={market}
        go={go}
        onOpenPlatforms={() => {
          setOpenPlatformsSignal((n) => n + 1)
          setView('campaigns')
        }}
        canEdit={canEdit}
        onEdit={onEdit}
      />
    )
  }

  if (view === 'campaigns') {
    return (
      <Campaigns
        feed={feed}
        market={market}
        go={go}
        find={null}
        openPlatformsSignal={openPlatformsSignal}
        onClipCampaign={async (campaignId) => ({
          ok: true,
          campaign_id: campaignId,
          title: '',
          marketplace: 'clipster',
          source_url: '',
          recommended_preset: '',
          required_tags: [],
          required_mentions: [],
          hints_file: null
        })}
      />
    )
  }

  if (view === 'clips') {
    return (
      <Clips
        feed={feed}
        market={market}
        go={go}
        campaign={clipsArg}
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
