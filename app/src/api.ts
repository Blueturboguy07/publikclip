import { invoke, convertFileSrc } from '@tauri-apps/api/core'
import type { PastedSource, PastedTerms } from './desk/pastedCampaign'
import { isTauriRuntime } from './editor/bridge'
import type { ViewsListResponse, ViewsRefreshResponse, ViewsSort } from './desk/types'
import type {
  AccountResumeAnswer,
  ApprovalMode,
  ReviewList,
  AdLabelFixAnswer,
  AdLabelStatusAnswer,
  AiEngine,
  AppealDraftSetAnswer,
  AppealMode,
  BotAccount,
  BotAccountRefreshHandleAnswer,
  BotOtherComputerMoveHereAnswer,
  BotOtherComputerStatusAnswer,
  BotBrowserStatus,
  BotLimitsAnswer,
  BotLimitsChange,
  BotMarketplaceChange,
  BotMarketplacesAnswer,
  BotPauseAnswer,
  BotResumeAnswer,
  BotSigninPick,
  BotSigninStart,
  BotSigninStatus,
  BotAnswer,
  BotPlatform,
  BotSetupStateAnswer,
  BotStatus,
  BotTopicsAnswer,
  CampaignAction,
  CampaignBriefAnswer,
  CampaignJoinedAnswer,
  SourceAddAnswer,
  SourceCheckAnswer,
  SourceRemoveAnswer,
  CaptionAnswer,
  CleanAnswer,
  ClipAction,
  ClipQueueAnswer,
  EngineSetting,
  PostNowAnswer,
  ProfitGetAnswer,
  ProfitProfile,
  ProfitSetAnswer,
  WipeAnswer,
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
  MarketplaceConnection,
  MarketplaceClipResult,
  MarketplaceEarningsResult,
  MarketplaceSubmitResult,
  MarketplaceSyncResult,
  ResearchActionResult,
  ResearchAvailability,
  ResearchList,
  ResearchQueueResult,
  SetupState,
  BusinessContextResponse,
  BusinessSocialKind,
  SyncSummary
} from './types'

/**
 * The bot on this computer. Each call answers `{ok: true, ...}` or `{ok: false, code, error}`;
 * it throws only when the app itself is broken. `code` "bot_preparing": ask again shortly.
 */
const call = <T = object>(verb: string, ...args: string[]) => invoke<BotAnswer<T>>('bot_app', { verb, args })
const opt = (flag: string, value?: string | number | boolean) =>
  value === undefined || value === '' ? [] : [flag, String(value)]

function reviewGesture<T>(event: Event, verb: string, ...args: string[]): Promise<BotAnswer<T>> {
  if (!event.isTrusted) {
    return Promise.resolve({ ok: false, code: 'desktop_required', error: 'Use the button in PublikClip.' })
  }
  return invoke<BotAnswer<T>>('bot_review_gesture', { verb, args })
}

export const bot = {
  status: async (): Promise<BotAnswer<BotStatus>> => {
    const res = await call<BotStatus>('status')
    if (res.ok && res.account_warmup) {
      res.accounts = res.accounts.map((a) => {
        const w = res.account_warmup?.[a.id]
        return w ? { ...a, warmup_day: w.warmup_day, warmup_days: w.warmup_days } : a
      })
    }
    return res
  },
  addAccount: (platform: BotPlatform, handle: string, channelId?: string) =>
    call<{ account: BotAccount }>(
      'account-add', '--platform', platform, '--handle', handle.trim(), ...opt('--channel-id', channelId?.trim())),
  /** opens a browser window where the person signs in; returns at once */
  connectAccount: (id: string) => call<{ started: boolean }>('account-connect', '--id', id),
  checkAccount: (id: string) => call<{ state: string; handle_seen: string | null }>('account-check', '--id', id),
  refreshAccountHandle: (id: string) => call<BotAccountRefreshHandleAnswer>('account-refresh-handle', '--id', id),
  setAccount: (id: string, change: { active?: boolean; posting?: boolean }) =>
    call('account-set', '--id', id, ...opt('--active', change.active), ...opt('--posting', change.posting)),
  removeAccount: (id: string, purge = false) => call('account-remove', '--id', id, ...(purge ? ['--purge'] : [])),
  accountResume: (id: string, opts?: { fullVolume?: boolean }) =>
    call<AccountResumeAnswer>('account-resume', '--id', id, ...(opts?.fullVolume ? ['--full-volume'] : [])),
  start: () => call('bot-start'),
  stop: () => call('bot-stop'),
  pause: (reason?: string) => call<BotPauseAnswer>('bot-pause', ...opt('--reason', reason)),
  resume: () => call<BotResumeAnswer>('bot-resume'),
  setClip: (id: string, action: ClipAction, account?: string) =>
    call('clip-set', '--id', id, '--action', action, ...opt('--account', account)),
  /** the editor job behind a bot clip, for "Open in editor" */
  clipJob: (id: string) => call<{ job_id: string; clip_index: number; path: string }>('clip-job', '--id', id),
  captionGet: (clipId: string) => call<CaptionAnswer>('caption-get', '--id', clipId),
  captionSet: (clipId: string, change: { title: string; caption: string } | { clear: true }) =>
    'clear' in change
      ? call<CaptionAnswer>('caption-set', '--id', clipId, '--clear')
      : call<CaptionAnswer>('caption-set', '--id', clipId, '--title', change.title, '--caption', change.caption),
  postNow: (clipId: string, accountId: string, opts?: { dryRun?: boolean; renderSha256?: string }) =>
    invoke<BotAnswer<PostNowAnswer> & Partial<Pick<PostNowAnswer, 'outcome' | 'reason' | 'url'>>>('bot_app', {
      verb: 'post-now',
      args: [
        '--clip', clipId, '--account', accountId,
        ...opt('--render-sha256', opts?.renderSha256),
        ...(opts?.dryRun ? ['--dry-run'] : [])
      ]
    }),
  setCampaign: (key: string, action: CampaignAction) => call('campaign-set', '--id', key, '--action', action),
  campaignAdd: (source: PastedSource, url: string, rules: string, terms: PastedTerms, footage: string[], documents: [string, string][]) =>
    call<{ id: string; status: 'added' | 'held'; reason: string | null; updated: boolean }>(
      'campaign-add', '--source', source, '--url', url, '--title', terms.title, '--platforms', terms.platforms.join(','),
      ...opt('--rules', rules), ...opt('--cpm', terms.cpm), ...opt('--min-views', terms.minViews),
      ...opt('--cap-per-post', terms.cap), ...opt('--budget-left', terms.budget), ...opt('--end-date', terms.end),
      ...opt('--footage', footage.length ? JSON.stringify(footage) : undefined),
      ...opt('--rule-document', documents.length ? JSON.stringify(documents) : undefined)),
  campaignEnd: (id: string) => call<{ status: 'ended' }>('campaign-end', '--id', id),
  campaignHandedIn: (id: string) => call<{ state: 'handed_in' }>('campaign-handed-in', '--id', id),
  campaignJoined: (key: string) => call<CampaignJoinedAnswer>('campaign-joined', '--id', key),
  campaignBrief: (id: string) => call<CampaignBriefAnswer>('campaign-brief', '--id', id),
  campaignBriefApprove: (id: string, revision: string, row: number) =>
    call<CampaignBriefAnswer>('campaign-brief-approve', '--id', id, '--revision', revision, '--row', String(row)),
  sourceCheck: (url: string) => call<SourceCheckAnswer>('source-check', '--url', url),
  sourceAdd: (campaignId: string, url: string) =>
    call<SourceAddAnswer>('source-add', '--campaign-id', campaignId, '--url', url),
  sourceRemove: (campaignId: string, url: string) =>
    call<SourceRemoveAnswer>('source-remove', '--campaign-id', campaignId, '--url', url),
  profitGet: () => call<ProfitGetAnswer>('profit-get'),
  profitSet: (change: { profile?: ProfitProfile; enabled?: boolean }) =>
    call<ProfitSetAnswer>('profit-set', ...opt('--profile', change.profile), ...opt('--enabled', change.enabled)),
  limitsGet: () => call<BotLimitsAnswer>('limits-get'),
  limitsSet: (change: BotLimitsChange) =>
    call<BotLimitsAnswer>(
      'limits-set',
      ...opt('--posting-hours', change.posting_hours),
      ...opt('--paid-per-day', change.paid_per_day),
      ...opt('--min-gap-minutes', change.min_gap_minutes),
      ...opt('--disk-cap-gb', change.disk_cap_gb),
      ...opt('--hold-new-clips', change.hold_new_clips)
    ),
  reviewList: () => call<ReviewList>('review-list'),
  reviewApprove: (event: Event, id: string, revision: string) =>
    reviewGesture<{ state: 'approved' }>(event, 'review-approve', '--id', id, '--revision', revision),
  reviewSkip: (id: string) => call<{ state: 'skipped' }>('review-skip', '--id', id),
  reviewUndo: (id: string) => call<{ state: 'waiting' }>('review-undo', '--id', id),
  reviewMode: (event: Event, name: string, mode: ApprovalMode) =>
    reviewGesture<BotMarketplacesAnswer>(event, 'review-mode-set', '--name', name, '--mode', mode),
  reviewManualPost: (event: Event, id: string, revision: string) =>
    reviewGesture<{ caption: string; title: string; video: string; upload_url: string }>(
      event, 'review-manual-post', '--id', id, '--revision', revision),
  reviewManualRecord: (event: Event, id: string, revision: string, url: string) =>
    reviewGesture<{ post_url: string; campaign_url: string; hand_in_required?: boolean }>(
      event, 'review-manual-record', '--id', id, '--revision', revision, '--url', url),
  marketplacesGet: () => call<BotMarketplacesAnswer>('marketplaces-get'),
  marketplacesSet: (change: BotMarketplaceChange) =>
    call<BotMarketplacesAnswer>(
      'marketplaces-set',
      '--name',
      change.name,
      '--new-clips',
      String(change.new_clips)
    ),
  connectionSelfConfirm: (name: string, confirmed: boolean) =>
    call<{ connection?: MarketplaceConnection }>(
      'connection-self-confirm',
      '--name',
      name,
      '--confirmed',
      confirmed ? 'true' : 'false'
    ),
  viewsList: (opts?: { account?: string | null; offset?: number; limit?: number; sort?: ViewsSort }) =>
    call<ViewsListResponse>(
      'views-list',
      ...opt('--account', opts?.account ?? undefined),
      ...opt('--offset', opts?.offset),
      ...opt('--limit', opts?.limit),
      ...opt('--sort', opts?.sort)
    ),
  viewsRefresh: (account?: string | null) =>
    call<ViewsRefreshResponse>('views-refresh', ...opt('--account', account ?? undefined)),
  viewsRefreshStatus: () => call<ViewsRefreshResponse>('views-refresh-status'),
  adlabelStatus: () => call<AdLabelStatusAnswer>('adlabel-status'),
  adlabelFix: (opts?: { limit?: number; dryRun?: boolean }) =>
    call<AdLabelFixAnswer>(
      'adlabel-fix',
      ...opt('--limit', opts?.limit),
      ...(opts?.dryRun ? ['--dry-run'] : [])
    ),
  cleanPreview: () => call<CleanAnswer>('clean-preview'),
  cleanRun: () => call<CleanAnswer>('clean-run'),
  wipe: (confirm: string) => call<WipeAnswer>('wipe', '--confirm', confirm),
  setupState: () => call<BotSetupStateAnswer>('setup-state'),
  topicsSet: (topics: string, accountId?: string) =>
    call<BotTopicsAnswer>('topics-set', '--topics', topics, ...opt('--account-id', accountId)),
  browserStatus: () => call<BotBrowserStatus>('browser-status'),
  browserInstall: () => call<BotBrowserStatus>('browser-install'),
  signinStart: (platform: BotPlatform, id?: string, opts?: { clean?: boolean; replace?: string }) =>
    call<BotSigninStart>(
      'account-signin-start',
      '--platform',
      platform,
      ...opt('--id', id),
      ...(opts?.clean ? ['--clean'] : []),
      ...opt('--replace', opts?.replace)
    ),
  signinStatus: (sessionId: string) =>
    call<BotSigninStatus>('account-signin-status', '--session', sessionId),
  signinPick: (sessionId: string, channelId: string, handle?: string) =>
    call<BotSigninPick>('account-signin-pick', '--session', sessionId, '--channel-id', channelId, ...opt('--handle', handle)),
  signinCancel: (sessionId: string) =>
    call<{ cancelled: boolean }>('account-signin-cancel', '--session', sessionId),
  otherComputerStatus: (refresh = false) =>
    call<BotOtherComputerStatusAnswer>('other-computer-status', ...(refresh ? ['--refresh'] : [])),
  otherComputerSet: (input: { kind: 'git' | 'folder'; name: string; url?: string; branch?: string; path?: string }) =>
    call<BotOtherComputerStatusAnswer>(
      'other-computer-set',
      '--kind',
      input.kind,
      '--name',
      input.name.trim(),
      ...opt('--url', input.url?.trim()),
      ...opt('--branch', input.branch?.trim()),
      ...opt('--path', input.path?.trim())
    ),
  otherComputerClear: () => call<BotOtherComputerStatusAnswer>('other-computer-clear'),
  otherComputerMoveHere: (id: string) => call<BotOtherComputerMoveHereAnswer>('other-computer-move-here', '--id', id),
  next: () => call<Record<string, unknown>>('next'),
  appealsList: () => call<Record<string, unknown>>('appeals-list'),
  appealShow: (id: string) => call<Record<string, unknown>>('appeal-show', '--id', id),
  appealSend: (id: string, draftRevision?: number | null) =>
    call<Record<string, unknown>>('appeal-send', '--id', id, ...opt('--draft-revision', draftRevision == null ? undefined : String(draftRevision))),
  appealSkip: (id: string) => call<Record<string, unknown>>('appeal-skip', '--id', id),
  appealDraftSet: (submissionId: string, text: string) =>
    call<AppealDraftSetAnswer>('appeal-draft-set', '--id', submissionId, '--text', text),
  setAppealsSettings: (change: { mode?: AppealMode; about?: string }) =>
    call<Record<string, unknown>>(
      'appeals-settings-set',
      ...(change.mode !== undefined ? ['--mode', change.mode] : []),
      ...(change.about !== undefined ? ['--about', change.about] : [])
    ),
  appealOpenFile: (path: string) => invoke<BotAnswer<Record<string, unknown>>>('appeal_open_file', { path }),
  clipQueue: (file: string, account: string, opts?: { campaign?: string; title?: string }) =>
    call<ClipQueueAnswer>(
      'clip-queue',
      '--file',
      file,
      '--account',
      account,
      ...opt('--campaign', opts?.campaign),
      ...opt('--title', opts?.title)
    )
}

/** Who does the AI work: one setting for the editor and the bot. */
export const ai = {
  engine: () => invoke<BotAnswer<EngineSetting>>('ai_engine'),
  setEngine: (engine: AiEngine) => invoke<BotAnswer<EngineSetting>>('ai_engine_set', { engine })
}

export const api = {
  runJob: (source: string, llm: string, captions?: string, profile?: string) =>
    invoke<void>('run_job', { source, llm, captions: captions || null, profile: profile || null }),
  resumeJob: (jobId: string, llm?: string, captions?: string, camera?: string) =>
    invoke<void>('resume_job', { jobId, llm, captions, camera }),
  /** stop the run that works now; resolves when nothing of it is left running */
  cancelRun: () => invoke<void>('cancel_run'),
  deleteJob: (jobId: string) => invoke<void>('delete_job', { jobId }),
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
    invoke<{ ok: boolean; items?: LibraryItem[] }>('audio_list', { kind, query })
      .then((r) => ({ ...r, items: r.items ?? [] })), // none when the network library could not be installed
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
  /** the saved login state; check re-reads it from the marketplace (accounts=true also refreshes linked accounts) */
  connections: (check?: string, accounts?: boolean) =>
    invoke<ConnectionsResult>('research_tool', {
      args: check
        ? accounts
          ? ['connections', '--check', check, '--accounts']
          : ['connections', '--check', check]
        : ['connections']
    }),
  /** opens the marketplace's own sign-in or account-linking window; ends with connection-event. No password ever passes here. */
  connectMarketplace: async (marketplace: string, accounts?: boolean): Promise<void> => {
    if (!isTauriRuntime()) return (await import('./editor/mock')).mockConnectMarketplace(marketplace, accounts)
    return invoke<void>('connect_marketplace', accounts ? { marketplace, accounts: true } : { marketplace })
  },
  /** opens the marketplace's own payout page in its signed-in bot profile; ends with connection-event and refreshes balances. */
  openPayouts: (marketplace: string) =>
    invoke<void>('connect_marketplace', { marketplace, payouts: true }),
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


async function callBusinessContext(args: string[]): Promise<BusinessContextResponse> {
  try {
    const res = await invoke<BusinessContextResponse | null>('business_context_tool', { args })
    if (res && typeof res === 'object' && 'ok' in res) return res
    return { ok: true, sources: [] }
  } catch (err) {
    return { ok: false, code: 'invoke_failed', error: String(err) }
  }
}

export const businessContext = {
  list: () => callBusinessContext(['list']),
  read: (source: string, opts?: { platform?: BusinessSocialKind | null; llm?: string; force?: boolean }) =>
    callBusinessContext([
      'read',
      source.trim(),
      ...(opts?.platform ? ['--platform', opts.platform] : []),
      ...(opts?.llm ? ['--llm', opts.llm] : []),
      ...(opts?.force ? ['--force'] : [])
    ]),
  refresh: (id: string, opts?: { llm?: string; force?: boolean }) =>
    callBusinessContext([
      'refresh',
      '--id',
      id,
      ...(opts?.llm ? ['--llm', opts.llm] : []),
      ...(opts?.force ? ['--force'] : [])
    ]),
  remove: (id: string) => callBusinessContext(['remove', '--id', id]),
  clear: () => callBusinessContext(['clear'])
}

/** micros → "$0.18" (publik API balances are integer micros of a dollar). */
export const dollars = (micros?: number | null) =>
  micros == null ? '' : '$' + (micros / 1_000_000).toFixed(2)

export const chatSetup = {
  turn: (
    engine: AiEngine,
    messages: { role: 'user' | 'assistant'; content: string }[],
    stateJson: Record<string, unknown>,
    toolsJson: unknown[]
  ) =>
    invoke<{
      ok: boolean
      engine?: string
      reply?: string
      tool_calls?: unknown[]
      quick_replies?: string[]
      done?: boolean
      cost_micros?: number
      code?: string
      error?: string
      top_up_url?: string | null
    }>('chat_setup_turn', { engine, messages, stateJson, toolsJson }),
  cancel: () => invoke<{ ok: boolean; gen?: number }>('chat_setup_cancel'),
  load: () => invoke<{ ok: boolean; session: unknown | null; error?: string }>('chat_setup_load'),
  save: (session: unknown) => invoke<{ ok: boolean; code?: string; error?: string }>('chat_setup_save', { session }),
  reset: () => invoke<{ ok: boolean; error?: string }>('chat_setup_reset')
}

/** The AI chat: same engines and keys as the set-up chat, its own prompt and history. */
export const aiChat = {
  turn: (
    engine: AiEngine,
    messages: { role: 'user' | 'assistant'; content: string }[],
    factsJson: Record<string, unknown>,
    toolsJson: unknown[]
  ) =>
    invoke<{
      ok: boolean
      reply?: string
      tool_calls?: unknown[]
      blocks?: unknown[]
      code?: string
      error?: string
      top_up_url?: string | null
    }>('ai_chat_turn', { engine, messages, factsJson, toolsJson }),
  cancel: () => invoke<{ ok: boolean }>('chat_setup_cancel'),
  load: () => invoke<{ ok: boolean; session: unknown | null; error?: string }>('ai_chat_load'),
  save: (session: unknown) => invoke<{ ok: boolean; error?: string }>('ai_chat_save', { session }),
  reset: () => invoke<{ ok: boolean; error?: string }>('ai_chat_reset')
}
