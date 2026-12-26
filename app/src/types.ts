export interface PipelineEvent {
  event: string
  /** from a run or a resume, not from a clip edit or a download beside it */
  run: boolean
  stage?: string
  fraction?: number
  message?: string
  job_id?: string
  ok?: boolean
  error?: string
  [key: string]: unknown
}

export interface Adjustment {
  rule: string
  factor: number
  reason: string
}

export interface MusicBrief {
  genre: string
  instruments: string[]
  mood: string
  theme: string
  energy: string
  bpm_range: string
  duck_intensity: string
  mood_prior?: string
  alternatives: { genre: string; mood: string; bpm_range: string }[]
}

export interface Clip {
  start: number
  end: number
  score: number
  best_platform: string
  platform_scores: Record<string, number>
  subscores: Record<string, number>
  adjustments: Adjustment[]
  signals_fired: string[]
  signals_missing: string[]
  confidence: string
  summary: string
  arousal_pct: number
  heatmap_pct: number | null
  curve_score: number
  music: MusicBrief | null
  t1_raw?: Record<string, unknown>
}

export interface RenderOutput {
  clip: number
  path: string
  score: number
  best_platform: string
  duration: number
  words: number
  event_tags: number
}

export interface JobResults {
  job_id: string
  dir: string
  ingest: {
    title: string
    heatmap: unknown[] | null
    probe: { duration_sec: number; width: number; height: number }
  } | null
  score: {
    clips: Clip[]
    llm_mode: string
    model: string
    scored_count: number
    /** publik API only (0.2.12+): the gateway's charges for this run's scoring calls */
    cost_micros?: number | null
    calls?: number | null
  } | null
  render: { outputs: RenderOutput[]; emoji_ok: boolean; caption_preset: string
    /** 0.2.15+: the camera these clips were made with */
    camera_settings?: { speaker_change: string } } | null
  events: { counts: Record<string, number>; timeline: unknown[]; arousal_source: string } | null
  candidates: { count: number; effective_weights: Record<string, number>; heatmap_present: boolean } | null
}

export interface JobSummary {
  id: string
  title: string | null
  ingested: boolean
  rendered: boolean
  /** the video file or URL as given (job.json, 0.2.12+; older jobs: the ingested file) */
  source?: string | null
  /** the last status the pipeline wrote: pending | running | done | failed */
  status?: string | null
  /** "<stage>: <message>" when the job failed */
  error?: string | null
  /** local time the job was made, "2026-12-11T15:15:02" */
  started_at?: string | null
}

export interface SetupState {
  has_gemini_key: boolean
  onboarded: boolean
}

/** publik_status: everything the UI shows about publik API — never the key. */
export interface UpdateNotice {
  current: string
  latest: string | null
  update_available: boolean
  url: string
}

export interface PublikStatus {
  /** the publik module saw claim_state "claimed" for this computer's install */
  signed_in: boolean
  handle: string | null
  /** how the app pays for AI: "publik" (stored by the gate at sign-in, or Connect your plan) / "own_key" (Use my own key) */
  choice: 'publik' | 'own_key' | null
  /** what resolve_provider() picks for a run: the install key, the own Gemini key, or neither yet */
  provider: 'publik' | 'own' | 'needs_own_key'
  balance_micros: number | null
  plan: { kind: 'none' | 'plan' | 'pack'; label: string | null }
  /** the one link for money: the wallet's top_up_url */
  top_up_url: string
  wallet_url: string
  /** the plans page; a plan starts with the 7-day free trial (a card is needed) */
  plans_url?: string
  has_gemini_key: boolean
  /** ~/.publikclip/publik-status.json, written by the pipeline after every publik API call */
  last_call: {
    needs_credit?: boolean
    message?: string | null
    top_up_url?: string | null
    disconnected?: boolean
  }
  /** publik_refresh only: true when GET /wallet answered */
  refreshed?: boolean | null
}

/* ---------- music / sfx library ---------- */

export interface LibraryItem {
  id: string
  path: string
  kind: 'music' | 'sfx'
  name: string
  duration: number
  bpm: number | null
  tags: string[]
  source: 'local' | 'freesound' | 'jamendo'
  source_id: string | null
  source_url: string | null
  licence: string | null
  attribution: string | null
  added_at: string
}

export interface AudioItem {
  id: string
  library_id: string
  path: string
  kind: 'music' | 'sfx'
  start: number
  duration: number
  gain_db: number
  fade_in: number
  fade_out: number
  loop: boolean
  duck: boolean
  suggested: boolean
}

export interface OnlineAudioResult {
  source: 'freesound' | 'jamendo'
  source_id: string
  name: string
  duration: number
  tags: string[]
  kind: 'music' | 'sfx'
  licence: string
  attribution: string
  download_url: string
  page_url: string
  rating: number
  downloads: number
}

export interface AudioKeysStatus {
  has_freesound_key: boolean
  has_jamendo_key: boolean
}

/* ---------- the Instagram loop ---------- */

export interface LoopMetrics {
  views?: number | null
  reach?: number | null
  likes?: number | null
  comments?: number | null
  saved?: number | null
  shares?: number | null
  reposts?: number | null
  total_interactions?: number | null
  ig_reels_avg_watch_time?: number | null
  ig_reels_video_view_total_time?: number | null
  reels_skip_rate?: number | null
}

export interface LoopLinked {
  job_id: string
  clip_index: number
  media_id: string | null
  link_source: string
  linked_at: number
  score: number
  reels_score: number
  config_version: number
  subscores: Record<string, number> | null
  adjustments: Adjustment[] | null
  signals_fired: string[] | null
  signals_missing: string[] | null
  summary: string
  clip_duration: number | null
  clip_thumb: string | null
  ig_thumb: string | null
  permalink: string | null
  caption: string | null
  posted_at: number | null
  media_deleted: boolean
  media_age_hours: number | null
  settling: boolean
  metrics: LoopMetrics | null
  snapshots: { age_hours: number | null; views: number | null }[]
  snapshot_count: number
}

export interface LoopSuggestion {
  media_id: string
  job_id: string
  clip_index: number
  confidence: number
  clip_summary: string
  clip_duration: number | null
  clip_thumb: string | null
  clip_reels_score: number | null
}

export interface LoopUnlinked {
  media_id: string
  thumb: string | null
  permalink: string | null
  caption: string
  posted_at: number | null
  duration_s: number | null
  copyright_flagged: boolean
  suggestion: LoopSuggestion | null
}

export interface LoopClip {
  job_id: string
  clip_index: number
  summary: string
  duration: number | null
  reels_score: number | null
  thumb: string | null
  linked: boolean
}

export interface CalibrationVersion {
  version: number
  constants: Record<string, number>
  fitted_from_n?: number | null
  spearman_rho?: number | null
  pairwise_acc?: number | null
  note?: string | null
  created_at?: number | null
}

export interface LoopReport {
  pairs: number
  ready: boolean
  note?: string
  spearman_rho?: number | null
  pairwise_accuracy?: number | null
  kendall_tau?: number | null
}

export interface LoopOverview {
  connected: boolean
  username: string | null
  last_synced_at: number | null
  linked: LoopLinked[]
  unlinked: LoopUnlinked[]
  clip_library: LoopClip[]
  report: LoopReport
  calibration: {
    active: CalibrationVersion
    history: CalibrationVersion[]
    qualifying_outcomes: number
    recomputable_outcomes: number
    threshold: number
  }
}

export interface SyncSummary {
  ok: boolean
  error?: string
  username?: string
  new_media?: number
  thumbs_cached?: number
  snapshots_pulled?: number
  tombstoned?: number
  fit?: { applied: boolean; version?: number; reason?: string }
}
