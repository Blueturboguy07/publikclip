import type { AudioKeysStatus, AudioItem, JobResults, JobSummary, LibraryItem, OnlineAudioResult } from '../types'
import type { RawStatus } from '../desk/types'
import type {
  BridgeAccount,
  BridgeClipJobResponse,
  BridgeClipSetResponse,
  BridgeStatusResponse,
  ClipAction,
  EditContext,
  EditState,
  OverlayItem,
  RenderProgressEvent
} from './types'

declare global {
  interface Window {
    __PUBLIKCLIP_MOCK_VIDEO__?: string
    __PUBLIKCLIP_MOCK_FAIL_RENDER__?: boolean
    __PUBLIKCLIP_MOCK_FAIL_USE_EDIT__?: string | boolean
    __PUBLIKCLIP_MOCK_CONTEXT_DELAY_MS__?: number
    __PUBLIKCLIP_MOCK_LOG__?: Array<{ verb: string; args: string[]; ok: boolean }>
  }
}

const SAMPLE_SVG_OVERLAY =
  'data:image/svg+xml;utf8,' +
  encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" width="420" height="240" viewBox="0 0 420 240">' +
      '<rect width="420" height="240" fill="#16171b" stroke="#ffb224" stroke-width="6"/>' +
      '<rect x="24" y="24" width="90" height="18" fill="#ffb224"/>' +
      '<text x="24" y="96" fill="#ece9e2" font-family="sans-serif" font-size="34" font-weight="700">SIGNAL PEAK</text>' +
      '<polyline points="24,190 92,165 150,180 210,115 275,140 340,78 396,105" fill="none" stroke="#3dd6a3" stroke-width="6"/>' +
      '</svg>'
  )

const SAMPLE_AI_OVERLAY =
  'data:image/svg+xml;utf8,' +
  encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" width="420" height="240" viewBox="0 0 420 240">' +
      '<rect width="420" height="240" fill="#12151c" stroke="#3dd6a3" stroke-width="6"/>' +
      '<circle cx="210" cy="110" r="56" fill="none" stroke="#ffb224" stroke-width="6"/>' +
      '<text x="210" y="198" text-anchor="middle" fill="#ece9e2" font-family="sans-serif" font-size="24" font-weight="700">AI B-ROLL CARD</text>' +
      '</svg>'
  )

function getMockVideoUrl(): string {
  if (typeof window !== 'undefined' && window.__PUBLIKCLIP_MOCK_VIDEO__) {
    return window.__PUBLIKCLIP_MOCK_VIDEO__
  }
  return '/mock-media/sample_clip.mp4'
}

const nowMs = Date.now()
const isoAgo = (mins: number) => new Date(nowMs - mins * 60_000).toISOString()

const mockAccounts: BridgeAccount[] = [
  {
    id: 'yt_main',
    platform: 'youtube',
    handle: 'SignalDaily',
    state: 'connected',
    state_why: null,
    active: true,
    posting: true,
    posts_today: 2,
    daily_cap: 4,
    views: 148200,
    next_slot_at: new Date(nowMs + 55 * 60_000).toISOString(),
    last_checked_at: isoAgo(4)
  },
  {
    id: 'ig_clips',
    platform: 'instagram',
    handle: 'signaldaily.reels',
    state: 'connected',
    state_why: null,
    active: true,
    posting: true,
    posts_today: 1,
    daily_cap: 3,
    views: 64300,
    next_slot_at: new Date(nowMs + 110 * 60_000).toISOString(),
    last_checked_at: isoAgo(6)
  },
  {
    id: 'tt_daily',
    platform: 'tiktok',
    handle: 'signaldaily',
    state: 'connected',
    state_why: null,
    active: true,
    posting: false,
    posts_today: 0,
    daily_cap: 3,
    views: 21400,
    next_slot_at: null,
    last_checked_at: isoAgo(9)
  },
  {
    id: 'ig_paused',
    platform: 'instagram',
    handle: 'backup.clips',
    state: 'paused',
    state_why: 'Paused by user',
    active: false,
    posting: false,
    posts_today: 0,
    daily_cap: 2,
    views: 5100,
    next_slot_at: null,
    last_checked_at: isoAgo(30)
  }
]

const mockThumb = (accent: string, label: string) =>
  'data:image/svg+xml;utf8,' +
  encodeURIComponent(
    `<svg xmlns="http://www.w3.org/2000/svg" width="90" height="160" viewBox="0 0 90 160">` +
      `<rect width="90" height="160" fill="#181a20"/>` +
      `<rect x="10" y="18" width="70" height="6" fill="${accent}"/>` +
      `<rect x="10" y="34" width="46" height="4" fill="#3a3d46"/>` +
      `<text x="45" y="138" text-anchor="middle" fill="${accent}" font-family="sans-serif" font-size="14" font-weight="700">${label}</text>` +
      `</svg>`
  )

const mockDesk: RawStatus = {
  time: isoAgo(2),
  paused: false,
  loop: { alive: true },
  earnings: {
    paid_usd: 42.5,
    est_usd: 18.2,
    views: 233900,
    views_with_warmups: 239000,
    posts: 9,
    tracked: 9,
    last_tracked: isoAgo(12)
  },
  money: {
    approved_net_usd: 31.4,
    approved_posts: 3,
    approved_posts_read: 3,
    pending_net_usd: 14.8,
    pending_posts: 2,
    pending_posts_read: 2,
    synced_at: isoAgo(15)
  },
  clips: { ready: 2, held: 2, blocked: 0, unpostable: 0 },
  posts_today: { yt_main: 2, ig_clips: 1, tt_daily: 0 },
  accounts: [
    { account: 'yt_main', platform: 'youtube', handle: 'SignalDaily', posts: 5, views: 148200, views_read: 5, views_at: isoAgo(10) },
    { account: 'ig_clips', platform: 'instagram', handle: 'signaldaily.reels', posts: 3, views: 64300, views_read: 3, views_at: isoAgo(12) },
    { account: 'tt_daily', platform: 'tiktok', handle: 'signaldaily', posts: 1, views: 21400, views_read: 1, views_at: isoAgo(18) }
  ],
  campaigns: [
    { id: 'camp_founders', title: 'Founder Stories', status: 'open', cpm: { youtube: 1.5, instagram: 1.2, tiktok: 1.0 }, need: { youtube: 5000, instagram: 4000 } },
    { id: 'camp_ai', title: 'AI Lab Breakdown', status: 'open', cpm: { youtube: 2.0, instagram: 1.6 }, need: { youtube: 10000 } }
  ],
  posts: [
    { id: 101, clip_id: 'clip_01', account: 'yt_main', platform: 'youtube', campaign: 'Founder Stories', title: 'Why small teams outship giants', status: 'posted', url: 'https://www.youtube.com/shorts/demo01', thumb_url: mockThumb('#ffb224', 'YT'), posted_at: isoAgo(4800), views: 54200, views_at: isoAgo(10), submission: 'paid', paid_usd: 42.5, net_usd: 42.5, need: 5000, job_id: 'mock_job_01', clip_index: 0 },
    { id: 102, clip_id: 'clip_02', account: 'yt_main', platform: 'youtube', campaign: 'AI Lab Breakdown', title: 'Three rules for latency budgets', status: 'posted', url: 'https://www.youtube.com/shorts/demo02', thumb_url: mockThumb('#3dd6a3', 'YT'), posted_at: isoAgo(3900), views: 38100, views_at: isoAgo(10), submission: 'approved', market_status: 'approved', net_usd: 19.4, need: 10000, job_id: 'mock_job_01', clip_index: 1 },
    { id: 103, clip_id: 'clip_remote_01', account: 'ig_clips', platform: 'instagram', campaign: 'Founder Stories', title: 'The cold-start distribution loop', status: 'posted', url: 'https://www.instagram.com/reel/demo03/', thumb_url: mockThumb('#ffb224', 'IG'), posted_at: isoAgo(3100), views: 29400, views_at: isoAgo(12), submission: 'approved', market_status: 'approved', net_usd: 12.0, need: 4000 },
    { id: 104, clip_id: 'clip_03', account: 'yt_main', platform: 'youtube', campaign: 'AI Lab Breakdown', title: 'Benchmarking local models honestly', status: 'posted', url: 'https://www.youtube.com/shorts/demo04', thumb_url: mockThumb('#ffb224', 'YT'), posted_at: isoAgo(2400), views: 22900, views_at: isoAgo(10), submission: 'submitted', est_payable_usd: 9.2, need: 10000, job_id: 'mock_job_01', clip_index: 0 },
    { id: 105, clip_id: 'clip_remote_02', account: 'ig_clips', platform: 'instagram', campaign: 'Founder Stories', title: 'Hiring the first systems engineer', status: 'posted', url: 'https://www.instagram.com/reel/demo05/', thumb_url: mockThumb('#8b8e96', 'IG'), posted_at: isoAgo(1800), views: 18700, views_at: isoAgo(12), submission: 'submitted', est_payable_usd: 5.6, need: 4000 },
    { id: 106, clip_id: 'clip_04', account: 'tt_daily', platform: 'tiktok', campaign: 'Founder Stories', title: 'Why meetings kill shipping cadence', status: 'posted', url: 'https://www.tiktok.com/@signaldaily/video/7400000001', thumb_url: mockThumb('#3dd6a3', 'TT'), posted_at: isoAgo(1300), views: 21400, views_at: isoAgo(18), submission: 'submitted', est_payable_usd: 4.1, need: 4000 },
    { id: 107, clip_id: 'clip_05', account: 'yt_main', platform: 'youtube', campaign: 'AI Lab Breakdown', title: 'What actually breaks at 100k RPS', status: 'posted', url: 'https://www.youtube.com/shorts/demo07', thumb_url: mockThumb('#ff5c49', 'YT'), posted_at: isoAgo(900), views: 19800, views_at: isoAgo(10), submission: 'rejected', rejection_note: 'Audio clipped in first two seconds', need: 10000, job_id: 'mock_job_01', clip_index: 1 },
    { id: 108, clip_id: 'clip_06', account: 'ig_clips', platform: 'instagram', campaign: 'Founder Stories', title: 'Pricing mistakes in year one', status: 'posted', url: 'https://www.instagram.com/reel/demo08/', thumb_url: mockThumb('#ffb224', 'IG'), posted_at: isoAgo(420), views: 16200, views_at: isoAgo(12), submission: 'submitted', est_payable_usd: 3.1, need: 4000, job_id: 'mock_job_01', clip_index: 0 },
    { id: 109, clip_id: 'clip_07', account: 'yt_main', platform: 'youtube', campaign: 'Founder Stories', title: 'How to read retention graphs', status: 'posted', url: 'https://www.youtube.com/shorts/demo09', thumb_url: mockThumb('#8b8e96', 'YT'), posted_at: isoAgo(180), views: 13200, views_at: isoAgo(10), submission: 'submitted', est_payable_usd: 2.5, need: 5000 }
  ],
  stored_clips: [
    { clip_id: 'clip_ready_01', title: 'Why hook timing beats production budget', account: 'yt_main', platform: 'youtube', campaign: 'Founder Stories', state: 'ready', made_at: isoAgo(95), job_id: 'mock_job_01', clip_index: 0 },
    { clip_id: 'clip_ready_02', title: 'Cutting dead air without sounding robotic', account: 'ig_clips', platform: 'instagram', campaign: 'AI Lab Breakdown', state: 'ready', made_at: isoAgo(65), job_id: 'mock_job_01', clip_index: 1 },
    { clip_id: 'clip_wait_01', title: 'Inside a 12-hour hardware debug', account: 'yt_main', platform: 'youtube', campaign: 'AI Lab Breakdown', state: 'held', why: 'Waiting for next evening pacing slot', why_code: 'waits_for_slot', held_at: isoAgo(45), made_at: isoAgo(140), job_id: 'mock_job_01', clip_index: 0 },
    { clip_id: 'clip_held_01', title: 'Cold email teardown live on stream', account: 'ig_clips', platform: 'instagram', campaign: 'Founder Stories', state: 'held', why: 'Held by hand: check headline spelling', held_at: isoAgo(30), made_at: isoAgo(120), job_id: 'mock_job_01', clip_index: 1 },
    { clip_id: 'clip_remote_held', title: 'Remote studio highlight reel', account: 'tt_daily', platform: 'tiktok', campaign: 'Founder Stories', state: 'held', why: 'Waiting for account check', held_at: isoAgo(25), made_at: isoAgo(110) },
    { clip_id: 'clip_gone_01', title: 'Older clip whose job folder was cleaned up', account: 'yt_main', platform: 'youtube', campaign: 'Founder Stories', state: 'ready', made_at: isoAgo(900), job_id: 'mock_job_gone', clip_index: 0, editable: false }
  ]
}

const mockLibrary: LibraryItem[] = [
  {
    id: 'lib_music_01',
    name: 'Midnight Pulse Underscore',
    kind: 'music',
    path: '/mock-media/midnight_pulse.wav',
    duration: 18.0,
    tags: ['ambient', 'pulse', 'tech'],
    bpm: 112,
    licence: 'CC0-1.0',
    attribution: null,
    source: 'local',
    source_id: null,
    source_url: null,
    added_at: isoAgo(1000)
  },
  {
    id: 'lib_sfx_01',
    name: 'Whoosh Transition In',
    kind: 'sfx',
    path: '/mock-media/whoosh_in.wav',
    duration: 0.8,
    tags: ['whoosh', 'transition'],
    bpm: null,
    licence: 'CC0-1.0',
    attribution: null,
    source: 'local',
    source_id: null,
    source_url: null,
    added_at: isoAgo(900)
  },
  {
    id: 'lib_sfx_02',
    name: 'Pop Callout Hit',
    kind: 'sfx',
    path: '/mock-media/pop_callout.wav',
    duration: 0.5,
    tags: ['pop', 'callout'],
    bpm: null,
    licence: 'CC-BY-4.0',
    attribution: 'Sound Pack Studio (CC-BY 4.0)',
    source: 'freesound',
    source_id: 'fs_002',
    source_url: 'https://freesound.org',
    added_at: isoAgo(800)
  }
]

function buildTrajectoryFrames(count: number): number[][] {
  const frames: number[][] = []
  for (let i = 0; i < count; i++) {
    const phase = i / Math.max(1, count - 1)
    const cx = 640 + Math.sin(phase * Math.PI * 2) * 140
    const w = 404
    const h = 720
    const x = Math.max(0, Math.min(1280 - w, cx - w / 2))
    frames.push([Math.round(x), 0, w, h])
  }
  return frames
}

function buildWords(): EditContext['words'] {
  const script = [
    'Most', 'teams', 'waste', 'half', 'their', 'week',
    'polishing', 'slides', 'instead', 'of', 'shipping', 'the',
    'actual', 'clip', 'that', 'earns', 'attention', 'right',
    'in', 'the', 'first', 'two', 'seconds', 'today.'
  ]
  return script.map((word, idx) => ({
    word,
    start: Number((0.8 + idx * 0.44).toFixed(2)),
    end: Number((1.18 + idx * 0.44).toFixed(2)),
    speaker: idx < 12 ? 0 : 1
  }))
}

function buildRms(): number[] {
  const out: number[] = []
  for (let i = 0; i < 120; i++) {
    const t = i / 10
    const silence = (t > 3.5 && t < 4.3) || (t > 7.6 && t < 8.3)
    out.push(silence ? 0.04 : Number((0.28 + 0.55 * Math.abs(Math.sin(i * 0.43))).toFixed(3)))
  }
  return out
}

function canonicalJson(v: unknown): string {
  if (v === null || typeof v !== 'object') return JSON.stringify(v)
  if (Array.isArray(v)) return '[' + v.map(canonicalJson).join(',') + ']'
  const keys = Object.keys(v as Record<string, unknown>).sort()
  return '{' + keys.map((k) => JSON.stringify(k) + ':' + canonicalJson((v as Record<string, unknown>)[k])).join(',') + '}'
}

function mockEditHash(edit: EditState): string {
  const str = canonicalJson(edit)
  let h = 2166136261
  for (let i = 0; i < str.length; i++) {
    h ^= str.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  return 'mock_' + (h >>> 0).toString(16).padStart(8, '0')
}

const mockRenderedHash: Record<string, string | null> = {}
const mockSavedEdits = new Set<string>()

const mockEditsStore: Record<string, EditState> = {
  'mock_job_01:0': {
    start: 0.8,
    end: 10.6,
    caption_preset: 'viral_gold',
    camera_mode: 'cut',
    remove_dead_space: false,
    disabled_cuts: [],
    overlays: [],
    audio: [
      {
        id: 'aud_init_1',
        library_id: 'lib_music_01',
        path: '/mock-media/midnight_pulse.wav',
        kind: 'music',
        start: 0,
        duration: 9.8,
        gain_db: -14,
        fade_in: 0.5,
        fade_out: 1.0,
        loop: true,
        duck: true,
        suggested: false
      }
    ],
    headline: {
      text: 'Why small teams outship giants',
      enabled: true,
      start: 0,
      end: 3.5
    }
  },
  'mock_job_01:1': {
    start: 1.2,
    end: 11.0,
    caption_preset: 'hormozi',
    camera_mode: 'pan',
    remove_dead_space: true,
    disabled_cuts: [],
    overlays: [],
    audio: [],
    headline: {
      text: 'Three rules for latency budgets',
      enabled: false,
      start: 0,
      end: 3.0
    }
  }
}

export const MOCK_JOBS: JobSummary[] = [
  { id: 'mock_job_01', title: 'Founder Systems Breakdown (Ep. 42)', ingested: true, rendered: true },
  { id: 'mock_job_02', title: 'Latency Budgets & Edge Rendering', ingested: true, rendered: true },
  { id: 'mock_job_03', title: 'Live Podcast Recording 2026-12-24', ingested: true, rendered: false }
]

export function getMockJobResults(jobId = 'mock_job_01'): JobResults {
  const videoUrl = getMockVideoUrl()
  return {
    job_id: jobId,
    dir: `/tmp/publikclip-mock/jobs/${jobId}`,
    ingest: {
      title: 'Founder Systems Breakdown (Ep. 42)',
      heatmap: null,
      probe: { duration_sec: 12.0, width: 1280, height: 720 }
    },
    score: {
      llm_mode: 'publik',
      model: 'mock-scorer',
      scored_count: 2,
      clips: [
        {
          start: 0.8,
          end: 10.6,
          score: 88,
          best_platform: 'youtube',
          summary: 'Why small teams outship giants in the first two seconds.',
          subscores: { hook: 91, clarity: 86, pacing: 88, retention: 85 },
          platform_scores: { youtube: 89, instagram: 84, tiktok: 86 },
          signals_fired: ['laughter', 'arousal'],
          signals_missing: ['replay_heatmap'],
          confidence: 'high',
          arousal_pct: 84,
          heatmap_pct: null,
          curve_score: 0.88,
          adjustments: [{ rule: 'opening_hook', factor: 1.08, reason: 'Clear contrast inside first 2s' }],
          music: {
            genre: 'ambient tech',
            mood: 'focused',
            energy: 'medium',
            bpm_range: '105-120',
            instruments: ['synth pulse', 'soft kick'],
            duck_intensity: 'medium',
            theme: 'Tight forward momentum without competing with speech',
            alternatives: []
          }
        },
        {
          start: 1.2,
          end: 11.0,
          score: 81,
          best_platform: 'instagram',
          summary: 'Three rules for latency budgets when shipping fast.',
          subscores: { hook: 82, clarity: 84, pacing: 79, retention: 80 },
          platform_scores: { youtube: 80, instagram: 83, tiktok: 78 },
          signals_fired: ['arousal'],
          signals_missing: ['laughter'],
          confidence: 'medium',
          arousal_pct: 71,
          heatmap_pct: null,
          curve_score: 0.81,
          adjustments: [],
          music: null
        }
      ]
    },
    render: {
      emoji_ok: true,
      caption_preset: 'viral_gold',
      outputs: [
        { clip: 0, path: videoUrl, score: 88, best_platform: 'youtube', duration: 9.8, words: 24, event_tags: 2 },
        { clip: 1, path: videoUrl, score: 81, best_platform: 'instagram', duration: 9.8, words: 20, event_tags: 1 }
      ]
    },
    events: { counts: { laugh: 1, gasp: 1 }, timeline: [], arousal_source: 'rms' },
    candidates: { count: 2, effective_weights: {}, heatmap_present: false }
  }
}

export function getMockDeskStatus(): RawStatus {
  return structuredClone(mockDesk)
}

export async function mockBotApp(verb: string, args: string[]): Promise<unknown> {
  if (verb === 'status') {
    const res: BridgeStatusResponse = {
      ok: true,
      bot: { installed: true, running: true, pid: 48102, posting_on: true },
      llm: 'publik',
      accounts: structuredClone(mockAccounts),
      desk: structuredClone(mockDesk)
    }
    return res
  }

  if (verb === 'clip-job') {
    const idIdx = args.indexOf('--id')
    const clipId = idIdx >= 0 ? args[idIdx + 1] : ''
    if (!clipId || clipId.includes('remote')) {
      const err: BridgeClipJobResponse = {
        ok: false,
        code: 'no_job',
        error: 'This clip was rendered on another computer and has no local job here.'
      }
      return err
    }
    const stored = mockDesk.stored_clips?.find((c) => c.clip_id === clipId)
    const posted = mockDesk.posts?.find((p) => p.clip_id === clipId)
    if (stored?.editable === false || posted?.editable === false || clipId.includes('gone')) {
      const err: BridgeClipJobResponse = {
        ok: false,
        code: 'job_gone',
        error: 'The source job folder for this clip is no longer on disk.'
      }
      return err
    }
    const jobId = stored?.job_id ?? posted?.job_id ?? 'mock_job_01'
    const clipIndex = stored?.clip_index ?? posted?.clip_index ?? 0
    const res: BridgeClipJobResponse = {
      ok: true,
      job_id: jobId,
      clip_index: clipIndex,
      path: getMockVideoUrl()
    }
    return res
  }

  if (verb === 'clip-set') {
    const idIdx = args.indexOf('--id')
    const actIdx = args.indexOf('--action')
    const accIdx = args.indexOf('--account')
    const clipId = idIdx >= 0 ? args[idIdx + 1] : ''
    const action = (actIdx >= 0 ? args[actIdx + 1] : '') as ClipAction
    const accountId = accIdx >= 0 ? args[accIdx + 1] : undefined

    if (!clipId || !action) {
      const err: BridgeClipSetResponse = { ok: false, code: 'bad_args', error: 'Clip id and action are required.' }
      return err
    }

    const account = accountId ? mockAccounts.find((a) => a.id === accountId) : undefined
    if (accountId && (!account || account.state !== 'connected')) {
      const err: BridgeClipSetResponse = {
        ok: false,
        code: 'account_not_connected',
        error: 'Selected account is not connected.'
      }
      return err
    }

    const labels: Record<ClipAction, { state: string; msg: string }> = {
      approve: {
        state: 'ready',
        msg: account ? `Queued for ${account.handle ?? account.id}` : 'Approved for posting'
      },
      hold: { state: 'held', msg: 'Held back' },
      drop: { state: 'blocked', msg: 'Dropped from queue' },
      retry: { state: 'ready', msg: 'Queued to retry' },
      post_next: {
        state: 'ready',
        msg: account ? `Queued next for ${account.handle ?? account.id}` : 'Set to post next'
      },
      use_edit: {
        state: 'ready',
        msg: 'Bot updated with edited render'
      }
    }

    if (action === 'use_edit') {
      const failUseEdit = typeof window !== 'undefined' ? window.__PUBLIKCLIP_MOCK_FAIL_USE_EDIT__ : false
      if (failUseEdit) {
        if (typeof window !== 'undefined' && Array.isArray(window.__PUBLIKCLIP_MOCK_LOG__)) {
          window.__PUBLIKCLIP_MOCK_LOG__.push({ verb, args: [...args], ok: false })
        }
        return {
          ok: false,
          code: 'check_failed',
          error: typeof failUseEdit === 'string' ? failUseEdit : 'Clip failed bot duration check.'
        }
      }
    }

    const outcome = labels[action]
    if (!outcome) {
      return { ok: false, code: 'unknown_action', error: `Unknown action: ${action}` }
    }

    const stored = mockDesk.stored_clips?.find((c) => c.clip_id === clipId)
    if (stored) {
      stored.state = outcome.state
      if (accountId) stored.account = accountId
      if (action === 'hold') stored.why = 'Held by hand.'
      if (action === 'approve' || action === 'retry' || action === 'post_next') {
        stored.why = null
        stored.why_code = null
      }
    }

    if (typeof window !== 'undefined' && Array.isArray(window.__PUBLIKCLIP_MOCK_LOG__)) {
      window.__PUBLIKCLIP_MOCK_LOG__.push({ verb, args: [...args], ok: true })
    }
    const res: BridgeClipSetResponse = {
      ok: true,
      clip_id: clipId,
      action,
      state: outcome.state,
      account: accountId ?? stored?.account ?? null,
      message: outcome.msg
    }
    return res
  }

  return { ok: false, code: 'unknown_verb', error: `Unknown bridge verb: ${verb}` }
}

export async function mockGetEditContext(jobId: string, clipIndex: number): Promise<EditContext> {
  const delayMs = typeof window !== 'undefined' ? Number(window.__PUBLIKCLIP_MOCK_CONTEXT_DELAY_MS__ || 0) : 0
  if (delayMs > 0) {
    await new Promise((r) => setTimeout(r, delayMs))
  }
  const key = `${jobId}:${clipIndex}`
  const edit = structuredClone(mockEditsStore[key] ?? mockEditsStore['mock_job_01:0'])
  const curHash = mockEditHash(edit)
  const hasSavedEdit = mockSavedEdits.has(key)
  if (!(key in mockRenderedHash)) {
    mockRenderedHash[key] = hasSavedEdit ? null : curHash
  }
  const renderedHash = mockRenderedHash[key]
  const renderedPath = getMockVideoUrl()
  const renderCurrent = !renderedPath
    ? false
    : hasSavedEdit
      ? Boolean(renderedHash) && renderedHash === curHash
      : true
  return {
    ok: true,
    has_saved_edit: hasSavedEdit,
    rendered_path: renderedPath,
    edit_hash: curHash,
    rendered_edit_hash: renderedHash,
    render_current: renderCurrent,
    window: { start: 0, end: 12 },
    media_path: getMockVideoUrl(),
    probe: { width: 1280, height: 720 },
    trajectory: { fps: 25, frames: buildTrajectoryFrames(300) },
    edit,
    words: buildWords(),
    rms: buildRms(),
    rms_grid: 0.1,
    events: [
      { type: 'laugh', start: 3.1, end: 3.4 },
      { type: 'gasp', start: 7.2, end: 7.5 }
    ],
    auto_cuts: [
      { start: 3.55, end: 4.25, kept: false, reason: '0.7s silence' },
      { start: 7.65, end: 8.25, kept: false, reason: '0.6s pause' }
    ],
    run_caption_preset: 'viral_gold'
  }
}

export async function mockSaveClipEdits(jobId: string, clipIndex: number, edit: EditState): Promise<void> {
  const key = `${jobId}:${clipIndex}`
  mockSavedEdits.add(key)
  mockEditsStore[key] = structuredClone(edit)
}

export async function mockRenderClip(
  jobId: string,
  clipIndex: number,
  onEvent: (ev: RenderProgressEvent) => void
): Promise<void> {
  const fail =
    typeof window !== 'undefined' &&
    (window.__PUBLIKCLIP_MOCK_FAIL_RENDER__ || new URLSearchParams(window.location.search).get('failRender') === '1')
  const key = `${jobId}:${clipIndex}`
  const snapEdit = structuredClone(mockEditsStore[key] ?? mockEditsStore['mock_job_01:0'])
  const renderedHash = mockEditHash(snapEdit)
  onEvent({ event: 'progress', message: 'Applying trim and crop...' })
  await new Promise((r) => setTimeout(r, 120))
  onEvent({ event: 'progress', message: 'Burning captions and mixing audio...' })
  await new Promise((r) => setTimeout(r, 120))
  if (fail) {
    onEvent({ event: 'result', ok: false, error: 'ffmpeg exited with code 1: simulated encoder error' })
    return
  }
  mockRenderedHash[key] = renderedHash
  const dur = snapEdit ? Math.max(1, snapEdit.end - snapEdit.start) : 9.8
  onEvent({
    event: 'result',
    ok: true,
    output: { path: getMockVideoUrl(), duration: Number(dur.toFixed(2)), edit_hash: renderedHash, edited: true }
  })
}

export async function mockSuggestVisuals(
  jobId: string,
  clipIndex: number,
  prefer: 'pexels' | 'gemini'
): Promise<{ ok: boolean; edit?: EditState; error?: string }> {
  const key = `${jobId}:${clipIndex}`
  const cur = structuredClone(mockEditsStore[key] ?? mockEditsStore['mock_job_01:0'])
  const item: OverlayItem = {
    id: `ov_${Date.now().toString(36)}`,
    query: prefer === 'gemini' ? 'AI signal pulse card' : 'Signal peak graph',
    source: prefer,
    image_path: prefer === 'gemini' ? SAMPLE_AI_OVERLAY : SAMPLE_SVG_OVERLAY,
    start: 0.6,
    end: 3.4,
    x: 0.5,
    y: 0.06,
    scale: 0.44,
    animation: 'pop',
    phrase: 'shipping the actual clip'
  }
  cur.overlays = [...cur.overlays, item]
  mockSavedEdits.add(key)
  mockEditsStore[key] = cur
  return { ok: true, edit: cur }
}

export async function mockSuggestAudio(): Promise<{ ok: boolean; audio: AudioItem[] }> {
  const item: AudioItem = {
    id: `aud_sug_${Date.now().toString(36)}`,
    library_id: 'lib_sfx_01',
    path: '/mock-media/whoosh_in.wav',
    kind: 'sfx',
    start: 2.8,
    duration: 0.8,
    gain_db: 0,
    fade_in: 0,
    fade_out: 0,
    loop: false,
    duck: false,
    suggested: true
  }
  return { ok: true, audio: [item] }
}

export async function mockAudioList(kind?: 'music' | 'sfx', query?: string): Promise<{ ok: boolean; items: LibraryItem[] }> {
  const q = (query ?? '').trim().toLowerCase()
  const items = mockLibrary.filter((it) => {
    if (kind && it.kind !== kind) return false
    if (q && !it.name.toLowerCase().includes(q) && !it.tags.some((t) => t.toLowerCase().includes(q))) return false
    return true
  })
  return { ok: true, items }
}

export async function mockAudioKeys(): Promise<AudioKeysStatus> {
  return { has_freesound_key: true, has_jamendo_key: true }
}

export async function mockAudioSearchOnline(
  query: string,
  kind: 'music' | 'sfx',
  cc0Only: boolean
): Promise<{ ok: boolean; results: OnlineAudioResult[]; error?: string }> {
  const results: OnlineAudioResult[] = [
    {
      source: 'freesound',
      source_id: 'fs_101',
      name: `${query || 'Studio'} ${kind === 'music' ? 'Beat' : 'Hit'}`,
      kind,
      duration: kind === 'music' ? 24 : 0.9,
      download_url: '',
      page_url: 'https://freesound.org',
      licence: 'CC0-1.0',
      attribution: 'Mock Freesound Author',
      tags: [kind, query || 'clean'],
      rating: 4.8,
      downloads: 420
    },
    ...(cc0Only
      ? []
      : [
          {
            source: 'jamendo' as const,
            source_id: 'jm_202',
            name: `${query || 'Clean'} Accent Track`,
            kind,
            duration: kind === 'music' ? 32 : 1.2,
            download_url: '',
            page_url: 'https://jamendo.com',
            licence: 'CC-BY-4.0',
            attribution: 'Mock Jamendo Artist (CC-BY 4.0)',
            tags: [kind, 'electronic'],
            rating: 4.5,
            downloads: 210
          }
        ])
  ]
  return { ok: true, results }
}

export async function mockAudioAddOnline(
  item: OnlineAudioResult
): Promise<{ ok: boolean; item?: LibraryItem; error?: string }> {
  const added: LibraryItem = {
    id: `lib_${item.source_id}`,
    name: item.name,
    kind: item.kind,
    path: `/mock-media/${item.source_id}.wav`,
    duration: item.duration,
    tags: item.tags,
    bpm: null,
    licence: item.licence,
    attribution: item.attribution,
    source: item.source,
    source_id: item.source_id,
    source_url: item.page_url,
    added_at: new Date().toISOString()
  }
  if (!mockLibrary.some((x) => x.id === added.id)) mockLibrary.push(added)
  return { ok: true, item: added }
}

export async function mockAudioRemove(id: string): Promise<{ ok: boolean }> {
  const idx = mockLibrary.findIndex((x) => x.id === id)
  if (idx >= 0) mockLibrary.splice(idx, 1)
  return { ok: true }
}

export async function mockExportClip(path: string, title?: string): Promise<string> {
  const slug = (title || 'clip').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'clip'
  void path
  return `/Users/you/Desktop/${slug}.mp4`
}
