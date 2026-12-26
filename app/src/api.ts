import { invoke, convertFileSrc } from '@tauri-apps/api/core'
import type {
  AiEngine,
  BotAccount,
  BotBrowserStatus,
  BotSigninPick,
  BotSigninStart,
  BotSigninStatus,
  BotAnswer,
  BotPlatform,
  BotStatus,
  CampaignAction,
  ClipAction,
  EngineSetting,
  UpdateNotice,
  AudioItem,
  AudioKeysStatus,
  ConnectionsResult,
    JobResults,
  JobSummary,
  LibraryItem,
  LoopOverview,
  OnlineAudioResult,
  PublikStatus,
  MarketplaceCampaignsResult,
  MarketplaceClipResult,
  MarketplaceEarningsResult,
  MarketplaceSubmitResult,
  MarketplaceSyncResult,
  ResearchActionResult,
  ResearchAvailability,
  ResearchList,
  ResearchQueueResult,
  SetupState,
  SyncSummary
} from './types'

/**
 * The bot on this computer. Each call answers `{ok: true, ...}` or `{ok: false, code, error}`;
 * it throws only when the app itself is broken. `code` "bot_preparing": ask again shortly.
 */
const call = <T = object>(verb: string, ...args: string[]) => invoke<BotAnswer<T>>('bot_app', { verb, args })
const opt = (flag: string, value?: string | boolean) => (value === undefined || value === '' ? [] : [flag, String(value)])

export const bot = {
  status: () => call<BotStatus>('status'),
  addAccount: (platform: BotPlatform, handle: string, channelId?: string) =>
    call<{ account: BotAccount }>(
      'account-add', '--platform', platform, '--handle', handle.trim(), ...opt('--channel-id', channelId?.trim())),
  /** opens a browser window where the person signs in; returns at once */
  connectAccount: (id: string) => call<{ started: boolean }>('account-connect', '--id', id),
  checkAccount: (id: string) => call<{ state: string; handle_seen: string | null }>('account-check', '--id', id),
  setAccount: (id: string, change: { active?: boolean; posting?: boolean }) =>
    call('account-set', '--id', id, ...opt('--active', change.active), ...opt('--posting', change.posting)),
  removeAccount: (id: string, purge = false) => call('account-remove', '--id', id, ...(purge ? ['--purge'] : [])),
  start: () => call('bot-start'),
  stop: () => call('bot-stop'),
  setClip: (id: string, action: ClipAction, account?: string) =>
    call('clip-set', '--id', id, '--action', action, ...opt('--account', account)),
  /** the editor job behind a bot clip, for "Open in editor" */
  clipJob: (id: string) => call<{ job_id: string; clip_index: number; path: string }>('clip-job', '--id', id),
  setCampaign: (key: string, action: CampaignAction) => call('campaign-set', '--id', key, '--action', action),
  browserStatus: () => call<BotBrowserStatus>('browser-status'),
  browserInstall: () => call<BotBrowserStatus>('browser-install'),
  signinStart: (platform: BotPlatform, id?: string) =>
    call<BotSigninStart>('account-signin-start', '--platform', platform, ...opt('--id', id)),
  signinStatus: (sessionId: string) =>
    call<BotSigninStatus>('account-signin-status', '--session', sessionId),
  signinPick: (sessionId: string, channelId: string, handle?: string) =>
    call<BotSigninPick>('account-signin-pick', '--session', sessionId, '--channel-id', channelId, ...opt('--handle', handle)),
  signinCancel: (sessionId: string) =>
    call<{ cancelled: boolean }>('account-signin-cancel', '--session', sessionId),
  next: () => call<Record<string, unknown>>('next')
}

/** Who does the AI work: one setting for the editor and the bot. */
export const ai = {
  engine: () => invoke<BotAnswer<EngineSetting>>('ai_engine'),
  setEngine: (engine: AiEngine) => invoke<BotAnswer<EngineSetting>>('ai_engine_set', { engine })
}

export const api = {
  runJob: (source: string, llm: string, captions: string) =>
    invoke<void>('run_job', { source, llm, captions }),
  resumeJob: (jobId: string, llm?: string, captions?: string, camera?: string) =>
    invoke<void>('resume_job', { jobId, llm, captions, camera }),
  jobResults: (jobId: string) => invoke<JobResults>('job_results', { jobId }),
  listJobs: () => invoke<JobSummary[]>('list_job_dirs'),
  saveGeminiKey: (key: string) => invoke<boolean>('save_gemini_key', { key }),
  setupState: () => invoke<SetupState>('get_setup_state'),
  markOnboarded: () => invoke<void>('mark_onboarded'),
  checkOllama: () => invoke<{ running: boolean; models: string[] }>('check_ollama'),
  exportClip: (path: string, title?: string) =>
    invoke<string>('export_clip', { path, title }),
  igStatus: () => invoke<{ connected: boolean; username?: string }>('ig_status'),
  igSync: () => invoke<SyncSummary>('ig_tool', { args: ['sync'] }),
  igOverview: () => invoke<LoopOverview>('ig_tool', { args: ['overview'] }),
  igLink: (jobId: string, clip: number, mediaId: string, source: 'manual' | 'match_confirmed') =>
    invoke<{ ok: boolean }>('ig_tool', {
      args: ['link', jobId, String(clip), mediaId, '--source', source]
    }),
  igUnlink: (mediaId: string) =>
    invoke<{ ok: boolean }>('ig_tool', { args: ['unlink', mediaId] }),
  igReject: (mediaId: string, jobId: string, clip: number) =>
    invoke<{ ok: boolean }>('ig_tool', { args: ['reject', mediaId, jobId, String(clip)] }),
  /** cheap: the files on disk and the last wallet read, no network */
  publikStatus: () => invoke<PublikStatus>('publik_status'),
  /** GET /wallet through the publik module; offline the last wallet stays */
  publikRefresh: () => invoke<PublikStatus>('publik_refresh'),
  /** the module's set_choice: Connect your plan or Use my own key (null: the gate stores publik at the next start) */
  publikSetChoice: (choice: 'publik' | 'own_key' | null) =>
    invoke<PublikStatus>('publik_set_choice', { choice }),
  /** one GET to GitHub's latest release on launch; offline it says nothing */
  checkUpdate: () => invoke<UpdateNotice>('check_update'),
  fileUrl: (path: string) => convertFileSrc(path),

  /* ---------- music / sfx library ---------- */
  audioImport: (paths: string[], kind: 'auto' | 'music' | 'sfx') =>
    invoke<{ ok: boolean; items: LibraryItem[]; error?: string }>('audio_import', { paths, kind }),
  audioList: (kind?: 'music' | 'sfx', query?: string) =>
    invoke<{ ok: boolean; items: LibraryItem[] }>('audio_list', { kind, query }),
  audioRemove: (id: string) => invoke<{ ok: boolean }>('audio_remove', { id }),
  audioSearch: (
    query: string,
    source: 'freesound' | 'jamendo' | 'all',
    kind: 'music' | 'sfx',
    maxDuration: number | undefined,
    allowAttribution: boolean
  ) =>
    invoke<{ ok: boolean; results: OnlineAudioResult[]; error?: string }>('audio_search', {
      query, source, kind, maxDuration, allowAttribution
    }),
  audioFetch: (source: 'freesound' | 'jamendo', sourceId: string) =>
    invoke<{ ok: boolean; item?: LibraryItem; error?: string }>('audio_fetch', { source, sourceId }),
  audioSuggest: (jobId: string, clip: number) =>
    invoke<{ ok: boolean; audio: AudioItem[]; error?: string }>('audio_suggest', { jobId, clip }),
  saveFreesoundKey: (key: string) => invoke<boolean>('save_freesound_key', { key }),
  saveJamendoKey: (key: string) => invoke<boolean>('save_jamendo_key', { key }),
  audioKeysStatus: () => invoke<AudioKeysStatus>('audio_keys_status'),
  runAudioBootstrap: () => invoke<void>('run_audio_bootstrap'),

  /* ---------- research (autoclip) ---------- */
  /** can the autoclip add-on run here; no network */
  researchStatus: () => invoke<ResearchAvailability>('research_status'),
  /** the saved suggestions only; never makes a request */
  researchList: () => invoke<ResearchList>('research_tool', { args: ['research', 'list', '--limit', '200'] }),
  /** the only call that goes to the network: `research run --scout` */
  researchRun: () => invoke<ResearchActionResult>('research_tool', { args: ['research', 'run', '--scout'] }),
  /** queue a suggestion; in app mode this also starts the clip job on its source video */
  researchQueue: (id: string) => invoke<ResearchQueueResult>('research_queue', { id }),
  researchDismiss: (id: string) =>
    invoke<ResearchActionResult>('research_tool', { args: ['research', 'dismiss', id] }),
  researchRestore: (id: string) =>
    invoke<ResearchActionResult>('research_tool', { args: ['research', 'restore', id] }),
  researchMarkUsed: (id: string) =>
    invoke<ResearchActionResult>('research_tool', { args: ['research', 'mark-used', id] }),
  /** the saved login state; check = true re-reads it from the marketplace */
  connections: (check?: string) =>
    invoke<ConnectionsResult>('research_tool', {
      args: check ? ['connections', '--check', check] : ['connections']
    }),
  /** opens the marketplace's own sign-in window; ends with the connection-event event. No password ever passes here. */
  connectMarketplace: (marketplace: string) => invoke<void>('connect_marketplace', { marketplace }),
  disconnect: (marketplace: string) =>
    invoke<ResearchActionResult>('research_tool', { args: ['disconnect', marketplace] }),

  /* marketplace campaigns, live scout, clip-source, direct URL submit, sync & earnings */
  marketplaceCampaigns: (source?: string, search?: string) =>
    invoke<MarketplaceCampaignsResult>('marketplace_campaigns', {
      source: source ?? null,
      search: search ?? null
    }),
  marketplaceScout: (source?: string) =>
    invoke<MarketplaceCampaignsResult>('marketplace_scout', { source: source ?? null }),
  marketplaceClipCampaign: (campaignId: string, llm?: string, captions?: string) =>
    invoke<MarketplaceClipResult>('marketplace_clip_campaign', {
      campaignId,
      llm: llm ?? null,
      captions: captions ?? null
    }),
  marketplaceSubmitUrl: (campaignId: string, postUrl: string, platform?: string) =>
    invoke<MarketplaceSubmitResult>('marketplace_submit_url', {
      campaignId,
      postUrl,
      platform: platform ?? null
    }),
  marketplaceSync: (source?: string) =>
    invoke<MarketplaceSyncResult>('marketplace_sync', { source: source ?? null }),
  marketplaceEarnings: () =>
    invoke<MarketplaceEarningsResult>('marketplace_earnings')
}

/** micros → "$0.18" (publik API balances are integer micros of a dollar). */
export const dollars = (micros?: number | null) =>
  micros == null ? '' : '$' + (micros / 1_000_000).toFixed(2)
