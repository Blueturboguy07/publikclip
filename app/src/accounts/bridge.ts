import { invoke, isTauri } from '@tauri-apps/api/core'
import { ai, bot } from '../api'
import { accountName } from '../desk/accounts'
import type { Lane } from '../desk/model'
import type { AccountReach, RawStatus } from '../desk/types'
import {
  cleanAppealItem,
  cleanAppealMode,
  cleanAppealsResponse
} from '../desk/appeals'
import type { AppealItem, AppealMode, AppealSettings, AppealsSnapshot } from '../desk/appeals'
import type {
  BotMarketplaceSetting,
  MarketplaceLinkState,
  MarketplaceLinkedAccount
} from '../types'
import { buildPreviewMarketplaces } from '../desk/marketplaceLinks'

/**
 * Typed bridge to `autoclip app <verb>`.
 * In Tauri this calls the typed `bot.*` and `ai.*` commands in `../api`.
 * In a plain browser preview (`!isTauri()`), a stateful in-memory mock answers
 * with the same JSON contract so UI work never blocks on the Rust side.
 */

export type Platform = 'youtube' | 'instagram' | 'tiktok'

export type AccountState =
  | 'connected'
  | 'sign_in_again'
  | 'paused'
  | 'blocked'
  | 'not_connected'
  | 'wrong_account'

export type LlmEngine = 'publik' | 'claude' | 'gemini' | 'ollama'

export interface BotInfo {
  installed: boolean
  /** null when the bot cannot tell: never shown as running or stopped */
  running: boolean | null
  pid: number | null
  posting_on: boolean
  paused_by_hand?: boolean
  code_version?: string | null
  running_code_version?: string | null
  posting?: boolean | null
  restart_error?: string | null
}

export interface Account {
  id: string
  platform: Platform
  handle: string
  /** null when the backend has not learned a real handle or channel link yet (BC3) */
  knownHandle?: string | null
  state: AccountState
  state_why: string | null
  active: boolean
  posting: boolean
  posts_today: number | null
  daily_cap: number | null
  views: number | null
  next_slot_at: string | null
  last_checked_at: string | null
  warmup_day?: number | null
  warmup_days?: number | null
  remote_conflict?: RemoteConflict | null
}

export interface RemoteConflict {
  computer: string
  stale: boolean
  age_minutes: number | null
  status_time: string | null
  reason: string
}

export interface AccountRefreshHandleSuccess {
  ok: true
  outcome: 'updated' | 'unchanged' | 'different_account' | 'sign_in_again' | 'blocked'
  changed: boolean
  account_id: string
  old_handle: string | null
  handle: string
  handle_seen: string | null
  offer_switch: boolean
  detail: string
  account: Account | null
}

export interface SigninStartOptions {
  clean?: boolean
  replace?: string
}

export interface OtherComputerSource {
  kind: 'git' | 'folder'
  name: string
  url?: string | null
  branch?: string | null
  path?: string | null
}

export interface OtherComputerAccount {
  id: string
  platform: Platform | string
  handle: string | null
  display_name: string
  computer: string
  state: RowState
  state_why: string | null
  active_on_remote: boolean
  posts_today: number | null
  last_post_at: string | null
  views: number | null
  posts_count: number
  url: string | null
  read_only: true
  reach?: AccountReach | null
}

export interface OtherComputerStatusSuccess {
  ok: true
  configured: boolean
  source: OtherComputerSource | null
  computer: string | null
  status_time: string | null
  fetched_at: string | null
  age_minutes: number | null
  stale: boolean
  offline: boolean
  refreshed: boolean
  refresh_error: string | null
  accounts: OtherComputerAccount[]
  posts: Array<Record<string, unknown>>
  /** that bot's own sums. Null when it sent none */
  totals?: { earnings?: Record<string, unknown>; money?: Record<string, unknown> } | null
}

export interface OtherComputerMoveHereSuccess {
  ok: true
  account_id: string
  platform: string
  handle: string | null
  moved_at: string
}

export interface BridgeFailure {
  ok: false
  code: string
  error: string
}

export interface StatusSuccess {
  ok: true
  bot: BotInfo
  llm: LlmEngine | null
  accounts: Account[]
  desk: RawStatus | null
}

export interface AccountAddSuccess {
  ok: true
  account: Account
}

export interface AccountConnectSuccess {
  ok: true
  started: boolean
}

export interface AccountCheckSuccess {
  ok: true
  state: AccountState
  handle_seen: string | null
}

export interface AccountSetSuccess {
  ok: true
  account?: Account
}

export interface AccountRemoveSuccess {
  ok: true
}

/** bot-start and bot-stop answer {ok, running, pid}; stop sends no pid. */
export interface BotActionSuccess {
  ok: true
  running: boolean | null
  pid: number | null
}

export interface SetLlmSuccess {
  ok: true
  llm?: LlmEngine
}

export interface BrowserStatusSuccess {
  ok: true
  ready: boolean
  kind: 'chrome' | 'msedge' | 'chromium' | 'custom' | null
  label: string | null
  executable: string | null
  needs_download: boolean
  headless_checks: boolean
  visible_window_reason: string
  visible_window_note: string
}

export interface SigninChannel {
  channel_id: string
  handle: string
  title: string
}

export type SigninSessionStatus =
  | 'downloading_browser'
  | 'opening'
  | 'waiting'
  | 'pick_channel'
  | 'connected'
  | 'wrong_account'
  | 'closed'
  | 'cancelled'
  | 'timeout'
  | 'error'

export interface SigninStartSuccess {
  ok: true
  session_id: string
  platform: Platform
  status: SigninSessionStatus
  browser_ready: boolean
  browser_kind: string | null
  visible_window: boolean
  visible_window_reason: string
  detail: string | null
}

export interface SigninStatusSuccess {
  ok: true
  session_id: string
  platform: Platform
  status: SigninSessionStatus
  progress_pct: number | null
  detail: string | null
  browser_kind: string | null
  browser_label: string | null
  visible_window: boolean
  visible_window_reason: string
  channels: SigninChannel[]
  account: Account | null
  handle_seen: string | null
  expected_handle: string | null
  reconnected: boolean
  error: string | null
  code: string | null
}

export interface SigninPickSuccess {
  ok: true
  account: Account
  reconnected: boolean
}

export interface SigninCancelSuccess {
  ok: true
  cancelled: boolean
}

export interface AppealsListSuccess {
  ok: true
  snapshot: AppealsSnapshot
}

export interface AppealActionSuccess {
  ok: true
  state: string
  appeal: AppealItem
}

export interface AppealActionFailure extends BridgeFailure {
  state?: string
  appeal?: AppealItem | null
}

export type AppealActionAnswer = AppealActionSuccess | AppealActionFailure

export interface AppealsSettingsSuccess {
  ok: true
  settings: AppealSettings
}

export interface AppealOpenFileSuccess {
  ok: true
}

export interface BotPauseSuccess {
  ok: true
  paused_by_hand: boolean
}

export interface AccountResumeSuccess {
  ok: true
  account?: string
}

export interface LimitRange {
  min: number
  max: number
}

export interface LimitsConfig {
  posting_start_hour: number
  posting_end_hour: number
  paid_per_day: number
  min_gap_minutes: number
  disk_cap_gb: number
  hold_new_clips: boolean
  ranges: {
    posting_start_hour: LimitRange
    posting_end_hour: LimitRange
    paid_per_day: LimitRange
    min_gap_minutes: LimitRange
    disk_cap_gb: LimitRange
  }
}

export interface LimitsSuccess {
  ok: true
  limits: LimitsConfig
}

export interface AdlabelStatusSuccess {
  ok: true
  with_label: number
  without_label: number
  unknown: number
}

export interface AdlabelFixSuccess {
  ok: true
  started: boolean
  queued?: number
}

export interface CleanPreviewSuccess {
  ok: true
  bytes: number
  files: number
  summary: string
}

export interface CleanRunSuccess {
  ok: true
  freed_bytes: number
  removed_files: number
}

export interface DeleteAllSuccess {
  ok: true
  deleted: boolean
  stayed?: string[] | string | null
}

export interface BotNextSuccess {
  ok: true
  stage: string
  human_required: boolean
  commands: string[]
  /** Where the `autoclip` command is on this computer. */
  cli?: string | null
  raw: Record<string, unknown>
}

export interface AccountGuideStep {
  title: string
  detail: string
}

export interface AccountGuidePlatform {
  platform: Platform
  title: string
  signup_url: string
  steps: AccountGuideStep[]
  warmup_note: string
}

export interface AccountGuideSuccess {
  ok: true
  guides: AccountGuidePlatform[]
}

export type BridgeAnswer<T> = T | BridgeFailure

export interface BotBridge {
  status(): Promise<BridgeAnswer<StatusSuccess>>
  accountAdd(input: { platform: Platform; handle: string; channelId?: string }): Promise<BridgeAnswer<AccountAddSuccess>>
  accountConnect(id: string): Promise<BridgeAnswer<AccountConnectSuccess>>
  accountCheck(id: string): Promise<BridgeAnswer<AccountCheckSuccess>>
  accountSet(input: { id: string; active: boolean; posting: boolean }): Promise<BridgeAnswer<AccountSetSuccess>>
  accountRemove(id: string, purge?: boolean): Promise<BridgeAnswer<AccountRemoveSuccess>>
  botStart(): Promise<BridgeAnswer<BotActionSuccess>>
  botStop(): Promise<BridgeAnswer<BotActionSuccess>>
  setLlm(engine: LlmEngine): Promise<BridgeAnswer<SetLlmSuccess>>
  browserStatus(): Promise<BridgeAnswer<BrowserStatusSuccess>>
  accountRefreshHandle?(id: string): Promise<BridgeAnswer<AccountRefreshHandleSuccess>>
  accountSigninStart(
    platform: Platform,
    accountId?: string,
    opts?: SigninStartOptions
  ): Promise<BridgeAnswer<SigninStartSuccess>>
  accountSigninStatus(sessionId: string): Promise<BridgeAnswer<SigninStatusSuccess>>
  accountSigninPick(sessionId: string, channelId: string, handle?: string): Promise<BridgeAnswer<SigninPickSuccess>>
  accountSigninCancel(sessionId: string): Promise<BridgeAnswer<SigninCancelSuccess>>
  appealsList(): Promise<BridgeAnswer<AppealsListSuccess>>
  appealShow(id: string): Promise<BridgeAnswer<{ ok: true; appeal: AppealItem }>>
  appealSend(id: string, draftRevision?: number | null): Promise<AppealActionAnswer>
  appealSkip(id: string): Promise<AppealActionAnswer>
  appealsSettingsSet(change: { mode?: AppealMode; about?: string }): Promise<BridgeAnswer<AppealsSettingsSuccess>>
  appealOpenFile(path: string): Promise<BridgeAnswer<AppealOpenFileSuccess>>
  botPause?(): Promise<BridgeAnswer<BotPauseSuccess>>
  botResume?(): Promise<BridgeAnswer<BotPauseSuccess>>
  accountResume?(account: string): Promise<BridgeAnswer<AccountResumeSuccess>>
  limitsGet?(): Promise<BridgeAnswer<LimitsSuccess>>
  limitsSet?(change: Partial<Omit<LimitsConfig, 'ranges'>>): Promise<BridgeAnswer<LimitsSuccess>>
  marketplacesGet?(): Promise<BridgeAnswer<{ ok: true; marketplaces: BotMarketplaceSetting[] }>>
  marketplacesSet?(change: { name: string; new_clips: boolean }): Promise<BridgeAnswer<{ ok: true; marketplaces: BotMarketplaceSetting[] }>>
  adlabelStatus?(): Promise<BridgeAnswer<AdlabelStatusSuccess>>
  adlabelFix?(limit?: number): Promise<BridgeAnswer<AdlabelFixSuccess>>
  cleanPreview?(): Promise<BridgeAnswer<CleanPreviewSuccess>>
  cleanRun?(): Promise<BridgeAnswer<CleanRunSuccess>>
  deleteAll?(confirm: string): Promise<BridgeAnswer<DeleteAllSuccess>>
  accountGuide?(platform?: Platform): Promise<BridgeAnswer<AccountGuideSuccess>>
  botNext?(): Promise<BridgeAnswer<BotNextSuccess>>
  otherComputerStatus?(refresh?: boolean): Promise<BridgeAnswer<OtherComputerStatusSuccess>>
  otherComputerSet?(input: {
    kind: 'git' | 'folder'
    name: string
    url?: string
    branch?: string
    path?: string
  }): Promise<BridgeAnswer<OtherComputerStatusSuccess>>
  otherComputerClear?(): Promise<BridgeAnswer<OtherComputerStatusSuccess>>
  otherComputerMoveHere?(id: string): Promise<BridgeAnswer<OtherComputerMoveHereSuccess>>
}

const VALID_PLATFORMS: Platform[] = ['youtube', 'instagram', 'tiktok']
const VALID_STATES: AccountState[] = [
  'connected',
  'sign_in_again',
  'paused',
  'blocked',
  'not_connected',
  'wrong_account'
]
const VALID_ENGINES: LlmEngine[] = ['publik', 'claude', 'gemini', 'ollama']

export function isPlatform(v: unknown): v is Platform {
  return typeof v === 'string' && (VALID_PLATFORMS as string[]).includes(v)
}

export function isLlmEngine(v: unknown): v is LlmEngine {
  return typeof v === 'string' && (VALID_ENGINES as string[]).includes(v)
}

export function cleanState(v: unknown): AccountState {
  if (typeof v === 'string' && (VALID_STATES as string[]).includes(v)) {
    return v as AccountState
  }
  return 'not_connected'
}

/** Format a handle per platform (AU2 / AC1): Instagram and TikTok carry one leading "@". */
export function formatHandle(platform: Platform, raw: string): string {
  const bare = raw.trim().replace(/^@+/, '')
  if (!bare) return ''
  return platform === 'instagram' || platform === 'tiktok' ? `@${bare}` : bare
}

/** Bare normalized key for matching handles across local and remote bot sources. */
export function handleKey(raw: string): string {
  return raw.trim().replace(/^@+/, '').toLowerCase()
}

/** A row of the Accounts table: 'unknown' is an account only the remote bot knows, whose sign-in it does not report. */
export type RowState = AccountState | 'unknown'

/**
 * Short state label shown in the Accounts table (AU1).
 * Uses one or two words for every state.
 */
export function stateLabel(account: { state: RowState; active: boolean }): string {
  if (!account.active && account.state === 'connected') return 'Paused'
  switch (account.state) {
    case 'unknown':
      return 'Unknown'
    case 'connected':
      return 'Connected'
    case 'sign_in_again':
      return 'Sign in'
    case 'paused':
      return 'Paused'
    case 'blocked':
      return 'Blocked'
    case 'wrong_account':
      return 'Wrong account'
    case 'not_connected':
    default:
      return 'Not connected'
  }
}

export type StateTone = 'ok' | 'warn' | 'err' | 'dim'

export function stateTone(account: { state: RowState; active: boolean }): StateTone {
  if (!account.active && account.state === 'connected') return 'dim'
  switch (account.state) {
    case 'connected':
      return 'ok'
    case 'sign_in_again':
      return 'warn'
    case 'blocked':
    case 'wrong_account':
      return 'err'
    case 'paused':
    case 'not_connected':
    default:
      return 'dim'
  }
}

/** AU5 / AC9: Only connected or paused accounts without an active other-computer conflict may enable posting. */
export function canPost(account: Pick<Account, 'state' | 'remote_conflict'>): boolean {
  if (account.remote_conflict) return false
  return account.state === 'connected' || account.state === 'paused'
}

/** Effective posting flag: wrong_account and other-computer conflicts never post even if a stale flag was true (AU5 / AC9). */
export function isPostingOn(account: Pick<Account, 'state' | 'posting' | 'remote_conflict'>): boolean {
  if (account.remote_conflict) return false
  return account.state !== 'wrong_account' && account.posting === true
}

function cleanNum(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : null
}

function cleanStr(v: unknown): string | null {
  if (typeof v !== 'string') return null
  const s = v.trim()
  return s ? s : null
}

export function cleanAccount(raw: unknown): Account | null {
  if (!raw || typeof raw !== 'object') return null
  const a = raw as Record<string, unknown>
  const id = cleanStr(a.id)
  if (!id || !isPlatform(a.platform)) return null
  const state = cleanState(a.state)
  let remoteConflict: RemoteConflict | null = null
  if (a.remote_conflict && typeof a.remote_conflict === 'object') {
    const rc = a.remote_conflict as Record<string, unknown>
    const computer = cleanStr(rc.computer)
    if (computer) {
      remoteConflict = {
        computer,
        stale: rc.stale === true,
        age_minutes: cleanNum(rc.age_minutes),
        status_time: cleanStr(rc.status_time),
        reason: cleanStr(rc.reason) ?? `Active on ${computer}.`
      }
    }
  }
  const posting = state === 'wrong_account' || remoteConflict !== null ? false : a.posting === true
  const knownHandle = cleanStr(a.handle)
  return {
    id,
    platform: a.platform,
    handle: knownHandle ?? id,
    knownHandle,
    state,
    state_why: cleanStr(a.state_why),
    active: a.active !== false && state !== 'paused',
    posting,
    posts_today: cleanNum(a.posts_today),
    daily_cap: cleanNum(a.daily_cap),
    views: cleanNum(a.views),
    next_slot_at: cleanStr(a.next_slot_at),
    last_checked_at: cleanStr(a.last_checked_at),
    warmup_day: cleanNum(a.warmup_day),
    warmup_days: cleanNum(a.warmup_days),
    remote_conflict: remoteConflict
  }
}


const REACH_STATES: readonly AccountReach['state'][] = ['likely_shadowbanned', 'low', 'ok', 'unknown']

/** RT: how the other computer judged this account's reach. Anything else than a known state is no judgement. */
function cleanReach(raw: unknown): AccountReach | null {
  if (!raw || typeof raw !== 'object') return null
  const r = raw as Record<string, unknown>
  const state = REACH_STATES.find((s) => s === r.state)
  if (!state) return null
  return {
    state,
    median: cleanNum(r.median),
    sampled: cleanNum(r.sampled) ?? 0,
    views: Array.isArray(r.views) ? r.views.flatMap((v) => cleanNum(v) ?? []) : [],
    reason: cleanStr(r.reason) ?? '',
    suggestions: Array.isArray(r.suggestions)
      ? r.suggestions.flatMap((s: unknown) => {
          const tip = s && typeof s === 'object' ? (s as Record<string, unknown>) : null
          const code = cleanStr(tip?.code)
          const words = cleanStr(tip?.text)
          return code && words ? [{ code, text: words } as AccountReach['suggestions'][number]] : []
        })
      : []
  }
}

function cleanOtherComputerStatus(res: RawSuccess): OtherComputerStatusSuccess {
  let source: OtherComputerSource | null = null
  if (res.source && typeof res.source === 'object') {
    const src = res.source as Record<string, unknown>
    const kind = src.kind === 'git' || src.kind === 'folder' ? src.kind : null
    if (kind) {
      source = {
        kind,
        name: cleanStr(src.name) ?? 'Other computer',
        url: cleanStr(src.url),
        branch: cleanStr(src.branch),
        path: cleanStr(src.path)
      }
    }
  }
  const computer = cleanStr(res.computer) ?? source?.name ?? null
  const accounts: OtherComputerAccount[] = Array.isArray(res.accounts)
    ? (res.accounts as unknown[])
        .filter((x): x is Record<string, unknown> => Boolean(x && typeof x === 'object'))
        .map((x) => {
          const id = cleanStr(x.id) ?? 'account'
          const plat = cleanStr(x.platform) ?? 'youtube'
          const handle = cleanStr(x.handle)
          const rawState = cleanStr(x.state)
          const state: RowState =
            rawState === 'unknown' ? 'unknown' : rawState ? cleanState(rawState) : 'connected'
          return {
            id,
            platform: isPlatform(plat) ? plat : plat,
            handle,
            display_name: cleanStr(x.display_name) ?? (handle ? `@${handle}` : id),
            computer: cleanStr(x.computer) ?? computer ?? 'Other computer',
            state,
            state_why: cleanStr(x.state_why),
            active_on_remote: x.active_on_remote !== false,
            posts_today: cleanNum(x.posts_today),
            last_post_at: cleanStr(x.last_post_at),
            views: cleanNum(x.views),
            posts_count: cleanNum(x.posts_count) ?? 0,
            url: cleanStr(x.url),
            read_only: true as const,
            reach: cleanReach(x.reach)
          }
        })
    : []
  const posts = Array.isArray(res.posts)
    ? (res.posts as unknown[]).filter((x): x is Record<string, unknown> => Boolean(x && typeof x === 'object'))
    : []
  return {
    ok: true,
    configured: res.configured === true && source !== null,
    source,
    computer,
    status_time: cleanStr(res.status_time),
    fetched_at: cleanStr(res.fetched_at),
    age_minutes: cleanNum(res.age_minutes),
    stale: res.stale === true,
    offline: res.offline === true,
    refreshed: res.refreshed === true,
    refresh_error: cleanStr(res.refresh_error),
    accounts,
    posts,
    totals: res.totals && typeof res.totals === 'object' ? (res.totals as OtherComputerStatusSuccess['totals']) : null
  }
}

function cleanBot(raw: unknown): BotInfo {
  if (!raw || typeof raw !== 'object') {
    return { installed: false, running: false, pid: null, posting_on: false, paused_by_hand: false }
  }
  const b = raw as Record<string, unknown>
  const restartError =
    typeof b.restart_error === 'string' && b.restart_error.trim() ? b.restart_error.trim() : null
  const codeVersion =
    typeof b.code_version === 'string' && b.code_version.trim() ? b.code_version.trim() : null
  const runningCodeVersion =
    typeof b.running_code_version === 'string' && b.running_code_version.trim()
      ? b.running_code_version.trim()
      : null
  const posting = typeof b.posting === 'boolean' ? b.posting : null
  return {
    installed: b.installed === true,
    running: typeof b.running === 'boolean' ? b.running : null,
    pid: cleanNum(b.pid),
    posting_on: b.posting_on === true,
    paused_by_hand: b.paused_by_hand === true || b.paused === true,
    ...(codeVersion ? { code_version: codeVersion } : {}),
    ...(runningCodeVersion ? { running_code_version: runningCodeVersion } : {}),
    ...(posting !== null ? { posting } : {}),
    ...(restartError ? { restart_error: restartError } : {})
  }
}

export const DEFAULT_ACCOUNT_GUIDES: AccountGuidePlatform[] = [
  {
    platform: 'youtube',
    title: 'YouTube Shorts channel',
    signup_url: 'https://www.youtube.com/channel_switcher',
    steps: [
      { title: 'Create a dedicated Brand Channel', detail: 'Use a clean name and avatar that match your clips.' },
      { title: 'Verify phone number in YouTube Studio', detail: 'Unlocks custom thumbnails and daily uploads.' },
      { title: 'Connect here and warm up', detail: 'Click YouTube below; start with 1-2 Shorts a day.' }
    ],
    warmup_note: 'New channels perform best after 3-5 days of normal watching and 1-2 daily uploads.'
  },
  {
    platform: 'instagram',
    title: 'Instagram Reels account',
    signup_url: 'https://www.instagram.com/accounts/emailsignup/',
    steps: [
      { title: 'Create a fresh account and switch to Creator', detail: 'Settings -> Account type -> Switch to professional (Creator).' },
      { title: 'Add a handle, bio, and profile photo', detail: 'Keep it public so campaign views can be tracked.' },
      { title: 'Connect here', detail: 'Click Instagram below and sign in inside the browser window.' }
    ],
    warmup_note: 'Browse Reels for a few minutes a day for 2-3 days before posting at full speed.'
  },
  {
    platform: 'tiktok',
    title: 'TikTok account',
    signup_url: 'https://www.tiktok.com/signup',
    steps: [
      { title: 'Sign up with an email or phone you control', detail: 'Pick a short handle and keep the profile public.' },
      { title: 'Complete your profile', detail: 'Add a photo and one-line bio before your first upload.' },
      { title: 'Connect here', detail: 'Click TikTok below and finish sign-in in the browser window.' }
    ],
    warmup_note: 'Watch and like clips in your niche for 1-2 days before turning automated posting on.'
  }
]

const DEFAULT_LIMIT_RANGES: LimitsConfig['ranges'] = {
  posting_start_hour: { min: 0, max: 23 },
  posting_end_hour: { min: 0, max: 23 },
  paid_per_day: { min: 1, max: 2 },
  min_gap_minutes: { min: 5, max: 180 },
  disk_cap_gb: { min: 1, max: 500 }
}

function cleanRange(raw: unknown, fallback: LimitRange): LimitRange {
  if (!raw || typeof raw !== 'object') return fallback
  const r = raw as Record<string, unknown>
  const minVal = r.min ?? r.min_hour
  const maxVal = r.max ?? r.max_hour
  const min = typeof minVal === 'number' && Number.isFinite(minVal) ? minVal : fallback.min
  const max = typeof maxVal === 'number' && Number.isFinite(maxVal) ? maxVal : fallback.max
  return { min, max }
}

function parsePostingHours(raw: unknown): { start: number; end: number } | null {
  if (typeof raw === 'string') {
    const m = /^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$/.exec(raw.trim())
    if (!m) return null
    const start = Number(m[1])
    const end = Number(m[3])
    if (Number.isFinite(start) && Number.isFinite(end)) return { start, end }
    return null
  }
  if (raw && typeof raw === 'object') {
    const o = raw as Record<string, unknown>
    if (typeof o.start === 'number' && typeof o.end === 'number') {
      return { start: o.start, end: o.end }
    }
  }
  return null
}

function formatPostingHours(startHour: number, endHour: number): string {
  // Sent as typed: the bot refuses an hour it does not take, nothing is changed silently.
  const hour = (h: number) => `${String(Math.trunc(h)).padStart(2, '0')}:00`
  return `${hour(startHour)}-${hour(endHour)}`
}

function cleanLimits(raw: Record<string, unknown>): LimitsConfig {
  const src = (raw.limits && typeof raw.limits === 'object' ? raw.limits : raw) as Record<string, unknown>
  const rr = (src.ranges && typeof src.ranges === 'object' ? src.ranges : raw.ranges && typeof raw.ranges === 'object' ? raw.ranges : {}) as Record<string, unknown>
  const parsedHours = parsePostingHours(src.posting_hours)
  const numOr = (v: unknown, fb: number) => (typeof v === 'number' && Number.isFinite(v) ? v : fb)
  return {
    posting_start_hour: numOr(src.posting_start_hour ?? parsedHours?.start, 9),
    posting_end_hour: numOr(src.posting_end_hour ?? parsedHours?.end, 23),
    paid_per_day: numOr(src.paid_per_day, 2),
    min_gap_minutes: numOr(src.min_gap_minutes ?? src.min_gap_min, 15),
    disk_cap_gb: numOr(src.disk_cap_gb, 20),
    hold_new_clips: Boolean(src.hold_new_clips),
    ranges: {
      posting_start_hour: cleanRange(rr.posting_start_hour ?? rr.posting_hours, DEFAULT_LIMIT_RANGES.posting_start_hour),
      posting_end_hour: cleanRange(rr.posting_end_hour ?? rr.posting_hours, DEFAULT_LIMIT_RANGES.posting_end_hour),
      paid_per_day: cleanRange(rr.paid_per_day, DEFAULT_LIMIT_RANGES.paid_per_day),
      min_gap_minutes: cleanRange(rr.min_gap_minutes ?? rr.min_gap_min, DEFAULT_LIMIT_RANGES.min_gap_minutes),
      disk_cap_gb: cleanRange(rr.disk_cap_gb, DEFAULT_LIMIT_RANGES.disk_cap_gb)
    }
  }
}

type RawSuccess = { ok: true } & Record<string, unknown>

function cleanAction(res: RawSuccess): BotActionSuccess {
  return { ok: true, running: typeof res.running === 'boolean' ? res.running : null, pid: cleanNum(res.pid) }
}

async function runTauri(call: () => Promise<unknown>): Promise<RawSuccess | BridgeFailure> {
  try {
    const raw = await call()
    if (!raw || typeof raw !== 'object') {
      return { ok: false, code: 'bad_reply', error: 'The bot returned an unreadable answer.' }
    }
    const res = raw as Record<string, unknown>
    if (res.ok !== true) {
      const code = cleanStr(res.code) ?? 'error'
      const fallback =
        code === 'bot_preparing'
          ? 'Setting up the bot. Try again in a moment.'
          : 'The bot could not finish that action.'
      return {
        ok: false,
        code,
        error: cleanStr(res.error) ?? fallback
      }
    }
    return { ...res, ok: true }
  } catch (err) {
    const msg = err instanceof Error ? err.message : String(err)
    return {
      ok: false,
      code: 'bridge_unavailable',
      error: msg || 'The local bot bridge is not available.'
    }
  }
}

const VALID_LINK_STATES = new Set<MarketplaceLinkState>(['linked', 'reconnect', 'not_linked', 'unknown'])

function cleanMarketplaceAccounts(raw: unknown): MarketplaceLinkedAccount[] {
  if (!Array.isArray(raw)) return []
  const out: MarketplaceLinkedAccount[] = []
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const rec = item as Record<string, unknown>
    const id = typeof rec.id === 'string' ? rec.id : ''
    const platform = typeof rec.platform === 'string' ? rec.platform.toLowerCase() : ''
    const handle = typeof rec.handle === 'string' ? rec.handle.trim().replace(/^@+/, '') : ''
    const rawState = typeof rec.state === 'string' ? (rec.state as MarketplaceLinkState) : 'unknown'
    const state: MarketplaceLinkState = VALID_LINK_STATES.has(rawState) ? rawState : 'unknown'
    if (id && (platform === 'youtube' || platform === 'instagram' || platform === 'tiktok')) {
      out.push({ id, platform, handle, state })
    }
  }
  return out
}

function cleanMarketplaces(raw: unknown): BotMarketplaceSetting[] {
  if (!Array.isArray(raw)) return []
  const out: BotMarketplaceSetting[] = []
  for (const item of raw) {
    if (item && typeof item === 'object' && typeof (item as Record<string, unknown>).name === 'string') {
      const rec = item as Record<string, unknown>
      const row: BotMarketplaceSetting = {
        name: String(rec.name),
        new_clips: Boolean(rec.new_clips)
      }
      if (rec.mode === 'ask_first' || rec.mode === 'automatic') row.mode = rec.mode
      if (typeof rec.manual_reason === 'string') row.manual_reason = rec.manual_reason
      if (typeof rec.terms_note === 'string') row.terms_note = rec.terms_note
      if (typeof rec.sync_supported === 'boolean') row.sync_supported = rec.sync_supported
      if (typeof rec.sync_reason === 'string' || rec.sync_reason === null) row.sync_reason = rec.sync_reason
      if (typeof rec.bot_browser_allowed === 'boolean') row.bot_browser_allowed = rec.bot_browser_allowed
      if (typeof rec.link_supported === 'boolean') row.link_supported = rec.link_supported
      if (typeof rec.accounts_checked_at === 'string' || rec.accounts_checked_at === null) {
        row.accounts_checked_at = rec.accounts_checked_at
      }
      if (Array.isArray(rec.accounts)) row.accounts = cleanMarketplaceAccounts(rec.accounts)
      out.push(row)
    }
  }
  return out
}

export function createTauriBridge(): BotBridge {
  return {
    async status() {
      const res = await runTauri(() => bot.status())
      if (!res.ok) return res
      const list = Array.isArray(res.accounts)
        ? res.accounts.map((item: unknown) => cleanAccount(item)).filter((a): a is Account => a !== null)
        : []
      const desk =
        res.desk && typeof res.desk === 'object' && !Array.isArray(res.desk)
          ? (res.desk as RawStatus)
          : null
      const botInfo = cleanBot(res.bot)
      if (res.paused_by_hand === true || desk?.paused === true) {
        botInfo.paused_by_hand = true
      }
      return {
        ok: true,
        bot: botInfo,
        llm: isLlmEngine(res.llm) ? res.llm : null,
        accounts: list,
        desk
      }
    },
    async accountAdd({ platform, handle, channelId }) {
      const ch = channelId?.trim() || undefined
      const res = await runTauri(() => bot.addAccount(platform, handle.trim(), ch))
      if (!res.ok) return res
      const account = cleanAccount(res.account)
      if (!account) {
        return { ok: false, code: 'bad_reply', error: 'The bot did not return the new account.' }
      }
      return { ok: true, account }
    },
    async accountConnect(id) {
      const res = await runTauri(() => bot.connectAccount(id))
      if (!res.ok) return res
      return { ok: true, started: res.started !== false }
    },
    async accountCheck(id) {
      const res = await runTauri(() => bot.checkAccount(id))
      if (!res.ok) return res
      return {
        ok: true,
        state: cleanState(res.state),
        handle_seen: cleanStr(res.handle_seen)
      }
    },
    async accountRefreshHandle(id) {
      const res = await runTauri(() => bot.refreshAccountHandle(id))
      if (!res.ok) return res
      const outcome = (cleanStr(res.outcome) ?? 'unchanged') as AccountRefreshHandleSuccess['outcome']
      return {
        ok: true,
        outcome,
        changed: res.changed === true,
        account_id: cleanStr(res.account_id) ?? id,
        old_handle: cleanStr(res.old_handle),
        handle: cleanStr(res.handle) ?? '',
        handle_seen: cleanStr(res.handle_seen),
        offer_switch: res.offer_switch === true,
        detail: cleanStr(res.detail) ?? '',
        account: res.account ? cleanAccount(res.account) : null
      }
    },
    async accountSet({ id, active, posting }) {
      const res = await runTauri(() => bot.setAccount(id, { active, posting }))
      if (!res.ok) return res
      const account = cleanAccount(res.account)
      return { ok: true, account: account ?? undefined }
    },
    async accountRemove(id, purge = false) {
      const res = await runTauri(() => bot.removeAccount(id, purge))
      if (!res.ok) return res
      return { ok: true }
    },
    async botStart() {
      const res = await runTauri(() => bot.start())
      if (!res.ok) return res
      return cleanAction(res)
    },
    async botStop() {
      const res = await runTauri(() => bot.stop())
      if (!res.ok) return res
      return cleanAction(res)
    },
    async setLlm(engine) {
      const res = await runTauri(() => ai.setEngine(engine))
      if (!res.ok) return res
      const chosen = isLlmEngine(res.engine) ? res.engine : isLlmEngine(res.llm) ? res.llm : engine
      return { ok: true, llm: chosen }
    },
    async browserStatus() {
      const res = await runTauri(() => invoke<Record<string, unknown>>('bot_app', { verb: 'browser-status', args: [] }))
      if (!res.ok) return res
      return {
        ok: true,
        ready: Boolean(res.ready),
        kind: (res.kind as BrowserStatusSuccess['kind']) ?? null,
        label: typeof res.label === 'string' ? res.label : null,
        executable: typeof res.executable === 'string' ? res.executable : null,
        needs_download: Boolean(res.needs_download),
        headless_checks: res.headless_checks !== false,
        visible_window_reason: typeof res.visible_window_reason === 'string' ? res.visible_window_reason : '',
        visible_window_note: typeof res.visible_window_note === 'string' ? res.visible_window_note : ''
      }
    },
    async accountSigninStart(platform, accountId, opts) {
      const args = ['--platform', platform]
      if (accountId && !opts?.clean && !opts?.replace) args.push('--id', accountId)
      if (opts?.clean || opts?.replace) args.push('--clean')
      if (opts?.replace) args.push('--replace', opts.replace)
      const res = await runTauri(() => invoke<Record<string, unknown>>('bot_app', { verb: 'account-signin-start', args }))
      if (!res.ok) return res
      return {
        ok: true,
        session_id: String(res.session_id ?? ''),
        platform: isPlatform(res.platform) ? res.platform : platform,
        status: (res.status as SigninSessionStatus) ?? 'opening',
        browser_ready: Boolean(res.browser_ready),
        browser_kind: typeof res.browser_kind === 'string' ? res.browser_kind : null,
        visible_window: res.visible_window !== false,
        visible_window_reason: typeof res.visible_window_reason === 'string' ? res.visible_window_reason : '',
        detail: typeof res.detail === 'string' ? res.detail : null
      }
    },
    async accountSigninStatus(sessionId) {
      const res = await runTauri(() =>
        invoke<Record<string, unknown>>('bot_app', { verb: 'account-signin-status', args: ['--session', sessionId] })
      )
      if (!res.ok) return res
      const rawAcc = res.account && typeof res.account === 'object' ? cleanAccount(res.account) : null
      const rawCh = Array.isArray(res.channels)
        ? (res.channels as Array<Record<string, unknown>>)
            .filter((c) => c && typeof c.channel_id === 'string')
            .map((c) => ({
              channel_id: String(c.channel_id),
              handle: typeof c.handle === 'string' ? c.handle : '',
              title: typeof c.title === 'string' ? c.title : ''
            }))
        : []
      return {
        ok: true,
        session_id: String(res.session_id ?? sessionId),
        platform: isPlatform(res.platform) ? res.platform : 'youtube',
        status: (res.status as SigninSessionStatus) ?? 'waiting',
        progress_pct: typeof res.progress_pct === 'number' ? res.progress_pct : null,
        detail: typeof res.detail === 'string' ? res.detail : null,
        browser_kind: typeof res.browser_kind === 'string' ? res.browser_kind : null,
        browser_label: typeof res.browser_label === 'string' ? res.browser_label : null,
        visible_window: res.visible_window !== false,
        visible_window_reason: typeof res.visible_window_reason === 'string' ? res.visible_window_reason : '',
        channels: rawCh,
        account: rawAcc,
        handle_seen: typeof res.handle_seen === 'string' ? res.handle_seen : null,
        expected_handle: typeof res.expected_handle === 'string' ? res.expected_handle : null,
        reconnected: Boolean(res.reconnected),
        error: typeof res.error === 'string' ? res.error : null,
        code: typeof res.code === 'string' ? res.code : null
      }
    },
    async accountSigninPick(sessionId, channelId, handle) {
      const args = ['--session', sessionId, '--channel-id', channelId]
      if (handle) args.push('--handle', handle)
      const res = await runTauri(() => invoke<Record<string, unknown>>('bot_app', { verb: 'account-signin-pick', args }))
      if (!res.ok) return res
      const acc = cleanAccount(res.account)
      if (!acc) return { ok: false, code: 'bad_reply', error: 'Account missing from reply.' }
      return { ok: true, account: acc, reconnected: Boolean(res.reconnected) }
    },
    async accountSigninCancel(sessionId) {
      const res = await runTauri(() =>
        invoke<Record<string, unknown>>('bot_app', { verb: 'account-signin-cancel', args: ['--session', sessionId] })
      )
      if (!res.ok) return res
      return { ok: true, cancelled: true }
    },
    async appealsList() {
      const res = await runTauri(() => bot.appealsList())
      if (!res.ok) return res
      return { ok: true, snapshot: cleanAppealsResponse(res) }
    },
    async appealShow(id) {
      const res = await runTauri(() => bot.appealShow(id))
      if (!res.ok) return res
      const item = cleanAppealItem(res.appeal)
      if (!item) return { ok: false, code: 'bad_reply', error: 'The bot did not return that appeal.' }
      return { ok: true, appeal: item }
    },
    async appealSend(id, draftRevision) {
      try {
        const raw = (await bot.appealSend(id, draftRevision)) as Record<string, unknown>
        const item = raw && typeof raw === 'object' ? cleanAppealItem(raw.appeal) : null
        const st = raw && typeof raw.state === 'string' ? raw.state : item?.state
        if (raw && raw.ok === true && item) {
          return { ok: true, state: st ?? item.state, appeal: item }
        }
        return {
          ok: false,
          code: typeof raw?.code === 'string' ? raw.code : 'send_failed',
          error: typeof raw?.error === 'string' ? raw.error : 'The appeal could not be sent.',
          state: st,
          appeal: item
        }
      } catch (err) {
        return {
          ok: false,
          code: 'bridge_error',
          error: err instanceof Error ? err.message : 'Could not reach the bot.'
        }
      }
    },
    async appealSkip(id) {
      try {
        const raw = (await bot.appealSkip(id)) as Record<string, unknown>
        const item = raw && typeof raw === 'object' ? cleanAppealItem(raw.appeal) : null
        const st = raw && typeof raw.state === 'string' ? raw.state : item?.state
        if (raw && raw.ok === true && item) {
          return { ok: true, state: st ?? item.state, appeal: item }
        }
        return {
          ok: false,
          code: typeof raw?.code === 'string' ? raw.code : 'skip_failed',
          error: typeof raw?.error === 'string' ? raw.error : 'The appeal could not be updated.',
          state: st,
          appeal: item
        }
      } catch (err) {
        return {
          ok: false,
          code: 'bridge_error',
          error: err instanceof Error ? err.message : 'Could not reach the bot.'
        }
      }
    },
    async appealsSettingsSet(change) {
      const res = await runTauri(() => bot.setAppealsSettings(change))
      if (!res.ok) return res
      const s = res.settings && typeof res.settings === 'object' ? (res.settings as Record<string, unknown>) : {}
      return {
        ok: true,
        settings: {
          mode: cleanAppealMode(s.mode ?? change.mode),
          about: typeof s.about === 'string' ? s.about.trim() : (change.about ?? '').trim()
        }
      }
    },
    async appealOpenFile(path) {
      const res = await runTauri(() => bot.appealOpenFile(path))
      if (!res.ok) return res
      return { ok: true }
    },
    async botPause() {
      const res = await runTauri(() => bot.pause())
      if (!res.ok) return res
      return { ok: true, paused_by_hand: res.paused_by_hand !== false }
    },
    async botResume() {
      const res = await runTauri(() => bot.resume())
      if (!res.ok) return res
      return { ok: true, paused_by_hand: res.paused_by_hand === true }
    },
    async accountResume(account) {
      const res = await runTauri(() => bot.accountResume(account))
      if (!res.ok) return res
      return { ok: true, account }
    },
    async marketplacesGet() {
      const res = await runTauri(() => bot.marketplacesGet())
      if (!res.ok) return res
      return { ok: true, marketplaces: cleanMarketplaces(res.marketplaces) }
    },
    async marketplacesSet(change) {
      const res = await runTauri(() => bot.marketplacesSet(change))
      if (!res.ok) return res
      return { ok: true, marketplaces: cleanMarketplaces(res.marketplaces) }
    },
    async limitsGet() {
      const res = await runTauri(() => bot.limitsGet())
      if (!res.ok) return res
      return { ok: true, limits: cleanLimits(res) }
    },
    async limitsSet(change) {
      const payload: {
        posting_hours?: string
        paid_per_day?: number
        min_gap_minutes?: number
        disk_cap_gb?: number
        hold_new_clips?: boolean
      } = {}
      if (change.posting_start_hour !== undefined && change.posting_end_hour !== undefined) {
        payload.posting_hours = formatPostingHours(change.posting_start_hour, change.posting_end_hour)
      }
      if (change.paid_per_day !== undefined) payload.paid_per_day = change.paid_per_day
      if (change.min_gap_minutes !== undefined) payload.min_gap_minutes = change.min_gap_minutes
      if (change.disk_cap_gb !== undefined) payload.disk_cap_gb = change.disk_cap_gb
      if (change.hold_new_clips !== undefined) payload.hold_new_clips = change.hold_new_clips
      const res = await runTauri(() => bot.limitsSet(payload))
      if (!res.ok) return res
      return { ok: true, limits: cleanLimits(res) }
    },
    async adlabelStatus() {
      const res = await runTauri(() => bot.adlabelStatus())
      if (!res.ok) return res
      return {
        ok: true,
        with_label: cleanNum(res.with_label) ?? 0,
        without_label: cleanNum(res.without_label) ?? 0,
        unknown: cleanNum(res.unknown) ?? 0
      }
    },
    async adlabelFix(limit) {
      const res = await runTauri(() => bot.adlabelFix(limit !== undefined ? { limit } : undefined))
      if (!res.ok) return res
      return {
        ok: true,
        started: res.started !== false,
        queued: cleanNum(res.queued ?? res.limit) ?? undefined
      }
    },
    async cleanPreview() {
      const res = await runTauri(() => bot.cleanPreview())
      if (!res.ok) return res
      const bytes = cleanNum(res.freed_bytes ?? res.bytes ?? res.total_bytes) ?? 0
      const files = cleanNum(res.file_count ?? res.files) ?? 0
      return {
        ok: true,
        bytes,
        files,
        summary: cleanStr(res.summary) ?? `${files} ${files === 1 ? 'temporary file' : 'temporary files'}`
      }
    },
    async cleanRun() {
      const res = await runTauri(() => bot.cleanRun())
      if (!res.ok) return res
      return {
        ok: true,
        freed_bytes: cleanNum(res.freed_bytes ?? res.bytes) ?? 0,
        removed_files: cleanNum(res.file_count ?? res.removed_files ?? res.files) ?? 0
      }
    },
    async deleteAll(confirm) {
      if (confirm !== 'DELETE') {
        return { ok: false, code: 'confirm_required', error: 'Type DELETE to confirm.' }
      }
      const res = await runTauri(() => bot.wipe('DELETE'))
      if (!res.ok) return res
      const stayed = Array.isArray(res.stayed)
        ? res.stayed.map((x) => {
            if (typeof x === 'string') return x
            if (x && typeof x === 'object') {
              const o = x as Record<string, unknown>
              const p = cleanStr(o.path)
              const r = cleanStr(o.reason)
              if (p && r) return `${p} (${r})`
              if (p) return p
              if (r) return r
            }
            return String(x)
          })
        : typeof res.stayed === 'string'
          ? res.stayed
          : null
      return { ok: true, deleted: true, stayed }
    },
    async otherComputerStatus(refresh = false) {
      const res = await runTauri(() => bot.otherComputerStatus(refresh))
      if (!res.ok) return res
      return cleanOtherComputerStatus(res)
    },
    async otherComputerSet(input) {
      const res = await runTauri(() => bot.otherComputerSet(input))
      if (!res.ok) return res
      return cleanOtherComputerStatus(res)
    },
    async otherComputerClear() {
      const res = await runTauri(() => bot.otherComputerClear())
      if (!res.ok) return res
      return cleanOtherComputerStatus(res)
    },
    async otherComputerMoveHere(id) {
      const res = await runTauri(() => bot.otherComputerMoveHere(id))
      if (!res.ok) return res
      return {
        ok: true,
        account_id: cleanStr(res.account_id) ?? id,
        platform: cleanStr(res.platform) ?? '',
        handle: cleanStr(res.handle),
        moved_at: cleanStr(res.moved_at) ?? new Date().toISOString()
      }
    },
    async botNext() {
      const res = await runTauri(() => bot.next())
      if (!res.ok) return res
      const cmds = (Array.isArray(res.commands) ? res.commands : [])
        .map((c) => cleanStr(typeof c === 'string' ? c : (c as { cmd?: unknown } | null)?.cmd))
        .filter((c): c is string => Boolean(c))
      return {
        ok: true,
        stage: cleanStr(res.stage) ?? 'ready',
        human_required: Boolean(res.human_required),
        commands: cmds,
        cli: cleanStr(res.cli) ?? null,
        raw: res
      }
    },
    async accountGuide(platform) {
      const filtered = platform
        ? DEFAULT_ACCOUNT_GUIDES.filter((g) => g.platform === platform)
        : DEFAULT_ACCOUNT_GUIDES
      return { ok: true, guides: filtered }
    }
  }
}

/* ---------- browser preview mock ---------- */

export type PreviewScenario = 'demo' | 'empty' | 'not_installed'

function detectPreviewScenario(): PreviewScenario {
  if (typeof window === 'undefined') return 'demo'
  try {
    const q = new URLSearchParams(window.location.search).get('accounts')
    if (q === 'empty' || q === 'not_installed' || q === 'demo') return q
    const stored = window.localStorage.getItem('accounts.preview')
    if (stored === 'empty' || stored === 'not_installed' || stored === 'demo') return stored
  } catch {
    // ignore storage errors
  }
  return 'demo'
}

function initialPreviewAccounts(scenario: PreviewScenario): Account[] {
  if (scenario !== 'demo') return []
  const now = Date.now()
  const inHours = (h: number) => new Date(now + h * 3600_000).toISOString()
  const agoMin = (m: number) => new Date(now - m * 60_000).toISOString()
  return [
    {
      id: 'yt_preview',
      platform: 'youtube',
      handle: 'Sample Clip Lab',
      state: 'connected',
      state_why: null,
      active: true,
      posting: false,
      posts_today: 2,
      daily_cap: 3,
      views: 42800,
      next_slot_at: inHours(2),
      last_checked_at: agoMin(14)
    },
    {
      id: 'ig_preview',
      platform: 'instagram',
      handle: '@sample.lab.clips',
      state: 'sign_in_again',
      state_why: 'Session expired',
      active: true,
      posting: false,
      posts_today: 1,
      daily_cap: 3,
      views: 30000,
      next_slot_at: null,
      last_checked_at: agoMin(45)
    },
    {
      id: 'tt_preview',
      platform: 'tiktok',
      handle: '@sample.tok',
      state: 'paused',
      state_why: null,
      active: false,
      posting: false,
      posts_today: null,
      daily_cap: 2,
      views: null,
      next_slot_at: null,
      last_checked_at: agoMin(90)
    }
  ]
}

export function createMockBridge(scenario: PreviewScenario = detectPreviewScenario()): BotBridge {
  let bot: BotInfo =
    scenario === 'not_installed'
      ? { installed: false, running: false, pid: null, posting_on: false }
      : { installed: true, running: false, pid: null, posting_on: false }
  let llm: LlmEngine | null = 'publik'
  let accounts: Account[] = initialPreviewAccounts(scenario)
  const pendingConnect = new Set<string>()
  const mockAppealSettings: AppealSettings = { mode: 'ask', about: '' }
  const mockAppeals: AppealItem[] = []
  let mockLimits: LimitsConfig = {
    posting_start_hour: 8,
    posting_end_hour: 23,
    paid_per_day: 3,
    min_gap_minutes: 120,
    disk_cap_gb: 25,
    hold_new_clips: false,
    ranges: { ...DEFAULT_LIMIT_RANGES }
  }
  let mockAdlabels = { with_label: 14, without_label: 2, unknown: 1 }
  let mockMarketplaces: BotMarketplaceSetting[] = buildPreviewMarketplaces()
  let mockCleanBytes = 412 * 1024 * 1024
  let mockCleanFiles = 18
  const mockSessions = new Map<
    string,
    {
      platform: Platform
      existingId: string | null
      replaceId: string | null
      clean: boolean
      expectedHandle: string | null
      polls: number
      mode: string
      channels: SigninChannel[]
    }
  >()
  let mockOtherSource: OtherComputerSource | null = null
  let mockOtherAccounts: OtherComputerAccount[] = []
  let mockOtherPosts: Array<Record<string, unknown>> = []
  let mockOtherTime: string | null = null
  let mockOtherMoved = new Set<string>()
  let seq = 1

  const syncPostingOn = () => {
    bot = { ...bot, posting_on: accounts.some((a) => isPostingOn(a) && a.active) }
  }

  return {
    async status() {
      syncPostingOn()
      return {
        ok: true,
        bot: { ...bot },
        llm,
        accounts: accounts.map((a) => ({ ...a })),
        desk: null
      }
    },
    async accountAdd({ platform, handle }) {
      const clean = handle.trim()
      if (!clean) return { ok: false, code: 'bad_handle', error: 'Enter a handle first.' }
      const id = `${platform}_${seq++}_${handleKey(clean).replace(/[^a-z0-9]/g, '').slice(0, 12) || 'acc'}`
      const acc: Account = {
        id,
        platform,
        handle: formatHandle(platform, clean),
        state: 'not_connected',
        state_why: null,
        active: true,
        posting: false,
        posts_today: null,
        daily_cap: null,
        views: null,
        next_slot_at: null,
        last_checked_at: null
      }
      accounts = [...accounts, acc]
      return { ok: true, account: { ...acc } }
    },
    async accountConnect(id) {
      const exists = accounts.some((a) => a.id === id)
      if (!exists) return { ok: false, code: 'not_found', error: 'Account not found.' }
      pendingConnect.add(id)
      return { ok: true, started: true }
    },
    async accountCheck(id) {
      const idx = accounts.findIndex((a) => a.id === id)
      if (idx === -1) return { ok: false, code: 'not_found', error: 'Account not found.' }
      const cur = accounts[idx]
      const nowIso = new Date().toISOString()
      if (pendingConnect.has(id)) {
        pendingConnect.delete(id)
        const next: Account = {
          ...cur,
          state: cur.active ? 'connected' : 'paused',
          state_why: null,
          last_checked_at: nowIso
        }
        accounts = accounts.map((a, i) => (i === idx ? next : a))
        return { ok: true, state: next.state, handle_seen: next.handle }
      }
      const next: Account = { ...cur, last_checked_at: nowIso }
      accounts = accounts.map((a, i) => (i === idx ? next : a))
      return { ok: true, state: next.state, handle_seen: next.handle }
    },
    async accountSet({ id, active, posting }) {
      const idx = accounts.findIndex((a) => a.id === id)
      if (idx === -1) return { ok: false, code: 'not_found', error: 'Account not found.' }
      const cur = accounts[idx]
      if (cur.state === 'wrong_account' && posting) {
        return { ok: false, code: 'wrong_account', error: 'Wrong account signed in. Sign in again before posting.' }
      }
      const nextState: AccountState =
        !active && cur.state === 'connected'
          ? 'paused'
          : active && cur.state === 'paused'
            ? 'connected'
            : cur.state
      const next: Account = {
        ...cur,
        active,
        posting: cur.state === 'wrong_account' ? false : posting,
        state: nextState
      }
      accounts = accounts.map((a, i) => (i === idx ? next : a))
      syncPostingOn()
      return { ok: true, account: { ...next } }
    },
    async accountRemove(id) {
      const before = accounts.length
      accounts = accounts.filter((a) => a.id !== id)
      if (accounts.length === before) {
        return { ok: false, code: 'not_found', error: 'Account not found.' }
      }
      syncPostingOn()
      return { ok: true }
    },
    async botStart() {
      if (!bot.installed) {
        return { ok: false, code: 'not_installed', error: 'The local bot is not installed on this computer.' }
      }
      bot = { ...bot, running: true, pid: 4210 }
      syncPostingOn()
      return { ok: true, running: true, pid: bot.pid }
    },
    async botStop() {
      bot = { ...bot, running: false, pid: null }
      syncPostingOn()
      return { ok: true, running: false, pid: null }
    },
    async setLlm(engine) {
      llm = engine
      return { ok: true, llm }
    },
    async browserStatus() {
      return {
        ok: true,
        ready: true,
        kind: 'chrome',
        label: 'Google Chrome',
        executable: null,
        needs_download: false,
        headless_checks: true,
        visible_window_reason: 'Platform sign-in opens a real browser window.',
        visible_window_note: 'Session checks run headless. Sign-in opens a browser window.'
      }
    },
    async accountRefreshHandle(id) {
      const idx = accounts.findIndex((a) => a.id === id)
      if (idx === -1) return { ok: false, code: 'no_such_account', error: 'Account not found.' }
      const cur = accounts[idx]
      const mode = typeof window !== 'undefined' ? new URLSearchParams(window.location.search).get('refresh') ?? '' : ''
      if (mode === 'different') {
        const seen = 'someone_else'
        return {
          ok: true,
          outcome: 'different_account',
          changed: false,
          account_id: cur.id,
          old_handle: cur.handle,
          handle: cur.handle,
          handle_seen: seen,
          offer_switch: true,
          detail: `Signed in as @${seen}, which is a different account from ${formatHandle(cur.platform, cur.handle)}. Use another account to switch.`,
          account: { ...cur }
        }
      }
      if (mode === 'renamed') {
        const nextHandle = `${cur.handle.replace(/^@/, '')}_new`
        const next = { ...cur, handle: nextHandle, state: 'connected' as const, state_why: null }
        accounts = accounts.map((a, i) => (i === idx ? next : a))
        return {
          ok: true,
          outcome: 'updated',
          changed: true,
          account_id: cur.id,
          old_handle: cur.handle,
          handle: nextHandle,
          handle_seen: nextHandle,
          offer_switch: false,
          detail: `Username updated to @${nextHandle}.`,
          account: { ...next }
        }
      }
      return {
        ok: true,
        outcome: 'unchanged',
        changed: false,
        account_id: cur.id,
        old_handle: cur.handle,
        handle: cur.handle,
        handle_seen: cur.handle,
        offer_switch: false,
        detail: `Username is still ${formatHandle(cur.platform, cur.handle)}.`,
        account: { ...cur }
      }
    },
    async accountSigninStart(platform, accountId, opts) {
      const sid = `si_mock_${seq++}`
      const mode = typeof window !== 'undefined' ? new URLSearchParams(window.location.search).get('ob') ?? '' : ''
      const clean = Boolean(opts?.clean || opts?.replace)
      const existing = accountId && !clean ? accounts.find((a) => a.id === accountId) ?? null : null
      pendingConnect.add(sid)
      ;(pendingConnect as unknown as Map<string, unknown>)
      mockSessions.set(sid, {
        platform,
        existingId: existing?.id ?? null,
        replaceId: opts?.replace ?? null,
        clean,
        expectedHandle: existing?.handle ?? null,
        polls: 0,
        mode,
        channels: [
          { channel_id: 'UC1111111111111111111111', handle: 'main_studio', title: 'Main Studio' },
          { channel_id: 'UC2222222222222222222222', handle: 'clips_daily', title: 'Clips Daily' },
          { channel_id: 'UC3333333333333333333333', handle: 'podcast_shorts', title: 'Podcast Shorts' }
        ]
      })
      const initStatus: SigninSessionStatus = mode === 'downloading' ? 'downloading_browser' : 'waiting'
      return {
        ok: true,
        session_id: sid,
        platform,
        status: initStatus,
        browser_ready: mode !== 'downloading',
        browser_kind: mode === 'downloading' ? null : 'chrome',
        visible_window: true,
        visible_window_reason: 'Platform sign-in opens a real browser window.',
        detail: mode === 'downloading' ? 'Downloading Chromium... 48%' : 'Browser window open. Finish signing in there.'
      }
    },
    async accountSigninStatus(sessionId) {
      const s = mockSessions.get(sessionId)
      if (!s) return { ok: false, code: 'not_found', error: 'Sign-in session not found.' }
      s.polls += 1
      const base = {
        ok: true as const,
        session_id: sessionId,
        platform: s.platform,
        browser_kind: 'chrome',
        browser_label: 'Google Chrome',
        visible_window: true,
        visible_window_reason: 'Platform sign-in opens a real browser window.',
        channels: [] as SigninChannel[],
        account: null as Account | null,
        handle_seen: null as string | null,
        expected_handle: s.expectedHandle,
        reconnected: Boolean(s.existingId),
        error: null as string | null,
        code: null as string | null
      }
      if (s.mode === 'downloading') {
        return { ...base, status: 'downloading_browser', progress_pct: 48, detail: 'Downloading Chromium... 48%' }
      }
      if (s.mode === 'waiting') {
        return { ...base, status: 'waiting', progress_pct: 100, detail: 'Browser window open. Finish signing in there.' }
      }
      if (s.mode === 'pick-channel' && s.platform === 'youtube') {
        return {
          ...base,
          status: 'pick_channel',
          progress_pct: 100,
          detail: 'Multiple YouTube channels found.',
          channels: s.channels
        }
      }
      if (s.mode === 'closed') {
        return {
          ...base,
          status: 'closed',
          progress_pct: 100,
          detail: null,
          code: 'window_closed',
          error: 'The sign-in window closed before sign-in finished.'
        }
      }
      if (s.mode === 'offline') {
        return {
          ...base,
          status: 'error',
          progress_pct: 0,
          detail: null,
          code: 'offline',
          error: 'Offline and no browser found. Connect to internet or install Chrome.'
        }
      }
      if (s.mode === 'wrong-account') {
        const exp = s.expectedHandle ?? 'sample.lab.clips'
        return {
          ...base,
          status: 'wrong_account',
          progress_pct: 100,
          handle_seen: 'personal_other',
          expected_handle: exp,
          code: 'wrong_account',
          detail: `Signed in as @personal_other, expected @${exp}.`,
          error: `Signed in as @personal_other, expected @${exp}.`
        }
      }
      // Default preview flow: auto-detect sign-in on first poll.
      let acc: Account | null = null
      if (s.existingId) {
        accounts = accounts.map((a) =>
          a.id === s.existingId ? { ...a, state: 'connected', state_why: null, last_checked_at: new Date().toISOString() } : a
        )
        acc = accounts.find((a) => a.id === s.existingId) ?? null
      } else {
        const baseHandle =
          s.platform === 'youtube' ? 'Creator Shorts' : s.platform === 'instagram' ? 'creator.reels' : 'creator.tok'
        const handle = s.clean ? `${baseHandle.replace(/\s+/g, '_').toLowerCase()}_${seq}` : baseHandle
        const existing = s.clean
          ? undefined
          : accounts.find((a) => a.platform === s.platform && handleKey(a.handle) === handleKey(handle))
        if (existing) {
          existing.state = 'connected'
          existing.state_why = null
          acc = { ...existing }
        } else {
          acc = {
            id: `${s.platform.slice(0, 2)}_${seq++}`,
            platform: s.platform,
            handle,
            state: 'connected',
            state_why: null,
            active: true,
            posting: false,
            posts_today: 0,
            daily_cap: 3,
            views: 0,
            next_slot_at: null,
            last_checked_at: new Date().toISOString()
          }
          accounts = [...accounts, acc]
        }
      }
      if (s.replaceId && acc && acc.id !== s.replaceId) {
        accounts = accounts.filter((a) => a.id !== s.replaceId)
      }
      syncPostingOn()
      return {
        ...base,
        status: 'connected',
        progress_pct: 100,
        detail: 'Connected.',
        account: acc,
        handle_seen: acc?.handle ?? null
      }
    },
    async accountSigninPick(sessionId, channelId, handle) {
      const s = mockSessions.get(sessionId)
      if (!s) return { ok: false, code: 'not_found', error: 'Sign-in session not found.' }
      const ch = s.channels.find((c) => c.channel_id === channelId)
      const h = handle || ch?.handle || channelId
      const acc: Account = {
        id: `yt_${seq++}`,
        platform: 'youtube',
        handle: h,
        state: 'connected',
        state_why: null,
        active: true,
        posting: false,
        posts_today: 0,
        daily_cap: 3,
        views: 0,
        next_slot_at: null,
        last_checked_at: new Date().toISOString()
      }
      accounts = [...accounts, acc]
      syncPostingOn()
      return { ok: true, account: { ...acc }, reconnected: false }
    },
    async accountSigninCancel(sessionId) {
      mockSessions.delete(sessionId)
      return { ok: true, cancelled: true }
    },
    async appealsList() {
      return {
        ok: true,
        snapshot: {
          settings: { ...mockAppealSettings },
          total: mockAppeals.length,
          total_sent: mockAppeals.filter((a) => a.already_tried).length,
          sent_today: 0,
          max_per_day: 1,
          counts: {},
          items: mockAppeals.map((a) => ({ ...a })),
          changes: [],
          source: 'local'
        }
      }
    },
    async appealShow(id) {
      const found = mockAppeals.find((a) => a.submission_id === id || a.cr_submission_id === id)
      if (!found) return { ok: false, code: 'not_found', error: 'Appeal not found.' }
      return { ok: true, appeal: { ...found } }
    },
    async appealSend(id) {
      const idx = mockAppeals.findIndex((a) => a.submission_id === id || a.cr_submission_id === id)
      if (idx < 0) return { ok: false, code: 'not_found', error: 'Appeal not found.' }
      const cur = mockAppeals[idx]
      if (cur.already_tried) {
        return {
          ok: false,
          code: 'already_sent',
          error: `This appeal was already sent or tried (state: ${cur.state}).`,
          state: cur.state,
          appeal: { ...cur }
        }
      }
      const nowIso = new Date().toISOString()
      const updated: AppealItem = {
        ...cur,
        state: 'sent',
        send_attempted_at: nowIso,
        sent_at: nowIso,
        already_tried: true,
        can_send: false,
        can_skip: false,
        updated_at: nowIso
      }
      mockAppeals[idx] = updated
      return { ok: true, state: 'sent', appeal: { ...updated } }
    },
    async appealSkip(id) {
      const idx = mockAppeals.findIndex((a) => a.submission_id === id || a.cr_submission_id === id)
      if (idx < 0) return { ok: false, code: 'not_found', error: 'Appeal not found.' }
      const cur = mockAppeals[idx]
      if (cur.already_tried) {
        return {
          ok: false,
          code: 'already_sent',
          error: `This appeal was already sent or tried (state: ${cur.state}).`,
          state: cur.state,
          appeal: { ...cur }
        }
      }
      const nowIso = new Date().toISOString()
      const updated: AppealItem = {
        ...cur,
        state: 'skipped',
        can_send: false,
        can_skip: false,
        updated_at: nowIso
      }
      mockAppeals[idx] = updated
      return { ok: true, state: 'skipped', appeal: { ...updated } }
    },
    async appealsSettingsSet(change) {
      if (change.mode) mockAppealSettings.mode = change.mode
      if (change.about !== undefined) mockAppealSettings.about = change.about.trim()
      return { ok: true, settings: { ...mockAppealSettings } }
    },
    async appealOpenFile() {
      return { ok: true }
    },
    async botPause() {
      bot = { ...bot, paused_by_hand: true }
      return { ok: true, paused_by_hand: true }
    },
    async botResume() {
      bot = { ...bot, paused_by_hand: false }
      return { ok: true, paused_by_hand: false }
    },
    async accountResume(account) {
      accounts = accounts.map((a) =>
        a.id === account || handleKey(a.handle) === handleKey(account)
          ? { ...a, state: 'connected', state_why: null, active: true }
          : a
      )
      return { ok: true, account }
    },
    async limitsGet() {
      return { ok: true, limits: { ...mockLimits, ranges: { ...mockLimits.ranges } } }
    },
    async marketplacesGet() {
      return {
        ok: true,
        marketplaces: mockMarketplaces.map((m) => ({
          ...m,
          accounts: m.accounts ? m.accounts.map((a) => ({ ...a })) : undefined
        }))
      }
    },
    async marketplacesSet(change) {
      const name = String(change.name ?? '').trim().toLowerCase()
      if (!name || typeof change.new_clips !== 'boolean') {
        return { ok: false, code: 'bad_args', error: 'Marketplace name and new_clips are required.' }
      }
      if (!mockMarketplaces.some((m) => m.name === name)) {
        return { ok: false, code: 'no_such_marketplace', error: `Unknown marketplace: ${name}` }
      }
      mockMarketplaces = mockMarketplaces.map((m) => (m.name === name ? { ...m, new_clips: change.new_clips } : m))
      return {
        ok: true,
        marketplaces: mockMarketplaces.map((m) => ({
          ...m,
          accounts: m.accounts ? m.accounts.map((a) => ({ ...a })) : undefined
        }))
      }
    },
    async limitsSet(change) {
      const next: LimitsConfig = {
        ...mockLimits,
        ...change,
        ranges: mockLimits.ranges
      }
      const check = (val: number, r: LimitRange, label: string) =>
        val < r.min || val > r.max ? `${label} must be between ${r.min} and ${r.max}.` : null
      const bad =
        check(next.posting_start_hour, next.ranges.posting_start_hour, 'Start hour') ??
        check(next.posting_end_hour, next.ranges.posting_end_hour, 'End hour') ??
        (next.posting_end_hour <= next.posting_start_hour ? 'End hour must be after start hour.' : null) ??
        check(next.paid_per_day, next.ranges.paid_per_day, 'Paid per day') ??
        check(next.min_gap_minutes, next.ranges.min_gap_minutes, 'Minimum gap') ??
        check(next.disk_cap_gb, next.ranges.disk_cap_gb, 'Disk cap')
      if (bad) return { ok: false, code: 'out_of_range', error: bad }
      mockLimits = next
      return { ok: true, limits: { ...mockLimits, ranges: { ...mockLimits.ranges } } }
    },
    async adlabelStatus() {
      return { ok: true, ...mockAdlabels }
    },
    async adlabelFix() {
      const queued = mockAdlabels.without_label
      mockAdlabels = { with_label: mockAdlabels.with_label + queued, without_label: 0, unknown: mockAdlabels.unknown }
      return { ok: true, started: true, queued }
    },
    async cleanPreview() {
      return { ok: true, bytes: mockCleanBytes, files: mockCleanFiles, summary: `${mockCleanFiles} temporary files` }
    },
    async cleanRun() {
      const freed = mockCleanBytes
      const removed = mockCleanFiles
      mockCleanBytes = 0
      mockCleanFiles = 0
      return { ok: true, freed_bytes: freed, removed_files: removed }
    },
    async deleteAll(confirm) {
      if (confirm !== 'DELETE') return { ok: false, code: 'confirm_required', error: 'Type DELETE to confirm.' }
      accounts = []
      bot = { ...bot, running: false, pid: null, posting_on: false, paused_by_hand: false }
      return { ok: true, deleted: true, stayed: ['Original videos', 'Exports in Downloads'] }
    },
    async botNext() {
      const stage = accounts.length === 0 ? 'connect_account' : bot.running ? 'running' : 'start_bot'
      const commands =
        accounts.length === 0
          ? ['autoclip app next', 'autoclip app account-signin-start --platform youtube']
          : ['autoclip app next', 'autoclip app status']
      return {
        ok: true,
        stage,
        human_required: accounts.length === 0,
        commands,
        raw: { ok: true, stage, human_required: accounts.length === 0, commands }
      }
    },
    async accountGuide(platform) {
      const list = platform ? DEFAULT_ACCOUNT_GUIDES.filter((g) => g.platform === platform) : DEFAULT_ACCOUNT_GUIDES
      return { ok: true, guides: list }
    },
    async otherComputerStatus() {
      const age = mockOtherTime ? Math.max(0, Math.floor((Date.now() - Date.parse(mockOtherTime)) / 60_000)) : null
      return {
        ok: true,
        configured: mockOtherSource !== null,
        source: mockOtherSource,
        computer: mockOtherSource?.name ?? null,
        status_time: mockOtherTime,
        fetched_at: mockOtherTime,
        age_minutes: age,
        stale: age !== null && age > 30,
        offline: false,
        refreshed: false,
        refresh_error: null,
        accounts: mockOtherAccounts,
        posts: mockOtherPosts
      }
    },
    async otherComputerSet(input) {
      mockOtherSource = {
        kind: input.kind,
        name: input.name.trim() || 'Other computer',
        url: input.url?.trim() || null,
        branch: input.branch?.trim() || (input.kind === 'git' ? 'pc-status' : null),
        path: input.path?.trim() || null
      }
      mockOtherTime = new Date(Date.now() - 45 * 60_000).toISOString()
      const comp = mockOtherSource.name
      mockOtherAccounts = [
        {
          id: 'yt_remote_1',
          platform: 'youtube',
          handle: 'studio_remote',
          display_name: '@studio_remote',
          computer: comp,
          state: 'connected',
          state_why: null,
          active_on_remote: true,
          posts_today: 2,
          last_post_at: new Date(Date.now() - 50 * 60_000).toISOString(),
          views: 18420,
          posts_count: 14,
          url: null,
          read_only: true
        },
        {
          id: 'ig_remote_1',
          platform: 'instagram',
          handle: 'reels_remote',
          display_name: '@reels_remote',
          computer: comp,
          state: 'connected',
          state_why: null,
          active_on_remote: true,
          posts_today: 1,
          last_post_at: new Date(Date.now() - 120 * 60_000).toISOString(),
          views: 6310,
          posts_count: 8,
          url: null,
          read_only: true
        }
      ]
      mockOtherPosts = [
        {
          id: 901,
          account: 'yt_remote_1',
          platform: 'youtube',
          handle: 'studio_remote',
          campaign: 'Creator Clips',
          status: 'published',
          posted_at: new Date(Date.now() - 50 * 60_000).toISOString(),
          views: 9400,
          computer: comp,
          read_only: true
        }
      ]
      return {
        ok: true,
        configured: true,
        source: mockOtherSource,
        computer: comp,
        status_time: mockOtherTime,
        fetched_at: new Date().toISOString(),
        age_minutes: 45,
        stale: true,
        offline: false,
        refreshed: true,
        refresh_error: null,
        accounts: mockOtherAccounts,
        posts: mockOtherPosts
      }
    },
    async otherComputerClear() {
      mockOtherSource = null
      mockOtherAccounts = []
      mockOtherPosts = []
      mockOtherTime = null
      return {
        ok: true,
        configured: false,
        source: null,
        computer: null,
        status_time: null,
        fetched_at: null,
        age_minutes: null,
        stale: false,
        offline: false,
        refreshed: false,
        refresh_error: null,
        accounts: [],
        posts: []
      }
    },
    async otherComputerMoveHere(id) {
      const acc = accounts.find((a) => a.id === id)
      if (!acc) return { ok: false, code: 'no_such_account', error: 'Account not found.' }
      mockOtherMoved.add(`${acc.platform}:${handleKey(acc.handle)}`)
      accounts = accounts.map((a) => (a.id === id ? { ...a, remote_conflict: null } : a))
      return {
        ok: true,
        account_id: acc.id,
        platform: acc.platform,
        handle: acc.handle,
        moved_at: new Date().toISOString()
      }
    }
  }
}

let activeBridge: BotBridge | null = null

export function getBotBridge(): BotBridge {
  if (!activeBridge) {
    activeBridge = isTauri() ? createTauriBridge() : createMockBridge()
  }
  return activeBridge
}

/** Merge local bot accounts with remote/local desk lanes so each account row has both controls and latest posts. */
export interface AccountRowModel {
  id: string
  platform: Platform | string
  displayName: string
  account: Account | null
  lane: Lane | null
  state: RowState
  stateWhy: string | null
  active: boolean
  posting: boolean
  views: number | null
  postsToday: number | null
  dailyCap: number | null
  nextSlotAt: string | null
  nextClip: string | null
  nextWhy: string | null
  nextPosting: boolean
  warmupDay: number | null
  warmupDays: number | null
  managed: boolean
  remoteComputer?: string | null
  lastPostAt?: string | null
  remoteConflict?: RemoteConflict | null
  reach?: AccountReach | null
}

export function buildAccountRows(
  accounts: Account[],
  lanes: Lane[],
  status: RawStatus | null,
  otherComputer?: OtherComputerStatusSuccess | null
): AccountRowModel[] {
  const reachOf = (id: string) => status?.accounts?.find((account) => account.account === id)?.reach
  const usedLanes = new Set<string>()
  const matchLane = (a: Account): Lane | null => {
    const byId = lanes.find((l) => l.account === a.id && l.platform === a.platform && !usedLanes.has(l.account))
    if (byId) {
      usedLanes.add(byId.account)
      return byId
    }
    const key = handleKey(a.handle)
    const byHandle = lanes.find(
      (l) => !usedLanes.has(l.account) && l.platform === a.platform && handleKey(l.name) === key
    )
    if (byHandle) {
      usedLanes.add(byHandle.account)
      return byHandle
    }
    return null
  }

  const rows: AccountRowModel[] = accounts.map((a) => {
    const lane = matchLane(a)
    const label = a.handle
      ? formatHandle(a.platform, a.handle)
      : accountName(a.id, status)
    return {
      id: a.id,
      platform: a.platform,
      displayName: label,
      account: a,
      lane,
      state: a.state,
      stateWhy: a.state_why,
      active: a.active,
      posting: isPostingOn(a),
      views: a.views ?? lane?.views.total ?? null,
      postsToday: a.posts_today ?? lane?.today ?? null,
      dailyCap: a.daily_cap,
      nextSlotAt: a.next_slot_at ?? lane?.next.at ?? null,
      nextClip: lane?.next.clip ?? null,
      nextWhy: lane?.next.why ?? null,
      nextPosting: lane?.next.posting ?? false,
      warmupDay: a.warmup_day ?? null,
      warmupDays: a.warmup_days ?? null,
      managed: true,
      remoteComputer: null,
      lastPostAt: lane?.posts[0]?.postedAt ?? null,
      remoteConflict: a.remote_conflict ?? null,
      reach: reachOf(lane?.account ?? a.id)
    }
  })

  const otherComputerIds = new Set<string>(
    otherComputer?.configured ? otherComputer.accounts.map((ra) => ra.id) : []
  )

  // Keep any remote-only lanes from the owner's remote bot (second source in PLAN.md).
  for (const lane of lanes) {
    if (usedLanes.has(lane.account) || otherComputerIds.has(lane.account)) continue
    const stoppedWhy = lane.next.why
    // The remote status says nothing about sign-in unless it is the reason the account is stopped.
    const signedOut =
      (status?.needs_you ?? []).some((n) => n.account === lane.account && n.code === 'login_required') ||
      (status?.blocks ?? []).some((b) => b.account === lane.account && b.kind === 'login_required') ||
      Boolean(stoppedWhy && /\b(login_required|sign[ -]?in|logged out|reauth)\b/i.test(stoppedWhy))
    const state: RowState = signedOut ? 'sign_in_again' : 'unknown'
    rows.push({
      id: lane.account,
      platform: lane.platform,
      displayName: lane.name,
      account: null,
      lane,
      state,
      stateWhy: stoppedWhy,
      active: !stoppedWhy && !signedOut,
      posting: false,
      views: lane.views.total,
      postsToday: lane.today,
      dailyCap: null,
      nextSlotAt: lane.next.at,
      nextClip: lane.next.clip,
      nextWhy: lane.next.why,
      nextPosting: lane.next.posting,
      warmupDay: null,
      warmupDays: null,
      managed: false,
      remoteComputer: null,
      lastPostAt: lane.posts[0]?.postedAt ?? null,
      remoteConflict: null,
      reach: reachOf(lane.account)
    })
  }

  // Append read-only accounts from the configured other computer (AC6).
  if (otherComputer?.configured && otherComputer.accounts.length > 0) {
    const compName = otherComputer.computer ?? otherComputer.source?.name ?? 'Other computer'
    for (const ra of otherComputer.accounts) {
      const plat = isPlatform(ra.platform) ? ra.platform : ra.platform
      const label = ra.handle
        ? isPlatform(plat)
          ? formatHandle(plat, ra.handle)
          : `@${ra.handle}`
        : ra.display_name || ra.id
      const lane = lanes.find(
        (l) =>
          (l.account === ra.id && l.platform === plat) ||
          (ra.handle && l.platform === plat && handleKey(l.name) === handleKey(ra.handle))
      ) ?? null
      rows.push({
        id: `other:${compName}:${ra.id}`,
        platform: plat,
        displayName: label,
        account: null,
        lane,
        state: ra.state,
        stateWhy: ra.state_why,
        active: ra.active_on_remote && ra.state !== 'paused',
        posting: false,
        views: ra.views,
        postsToday: ra.posts_today,
        dailyCap: null,
        nextSlotAt: null,
        nextClip: null,
        nextWhy: null,
        nextPosting: false,
        warmupDay: null,
        warmupDays: null,
        managed: false,
        remoteComputer: ra.computer || compName,
        lastPostAt: ra.last_post_at,
        remoteConflict: null,
        reach: ra.reach ?? (lane && reachOf(lane.account))
      })
    }
  }

  return rows
}
