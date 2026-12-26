import { invoke, isTauri } from '@tauri-apps/api/core'
import { ai, bot } from '../api'
import { accountName } from '../desk/accounts'
import type { Lane } from '../desk/model'
import type { RawStatus } from '../desk/types'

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
}

export interface Account {
  id: string
  platform: Platform
  handle: string
  state: AccountState
  state_why: string | null
  active: boolean
  posting: boolean
  posts_today: number | null
  daily_cap: number | null
  views: number | null
  next_slot_at: string | null
  last_checked_at: string | null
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
  accountSigninStart(platform: Platform, accountId?: string): Promise<BridgeAnswer<SigninStartSuccess>>
  accountSigninStatus(sessionId: string): Promise<BridgeAnswer<SigninStatusSuccess>>
  accountSigninPick(sessionId: string, channelId: string, handle?: string): Promise<BridgeAnswer<SigninPickSuccess>>
  accountSigninCancel(sessionId: string): Promise<BridgeAnswer<SigninCancelSuccess>>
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

/** AU5: Only connected or paused accounts may enable posting; wrong_account, blocked, not_connected, sign_in_again cannot. */
export function canPost(account: Pick<Account, 'state'>): boolean {
  return account.state === 'connected' || account.state === 'paused'
}

/** Effective posting flag: wrong_account never posts even if a stale flag was true (AU5). */
export function isPostingOn(account: Pick<Account, 'state' | 'posting'>): boolean {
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
  const posting = state === 'wrong_account' ? false : a.posting === true
  return {
    id,
    platform: a.platform,
    handle: cleanStr(a.handle) ?? id,
    state,
    state_why: cleanStr(a.state_why),
    active: a.active !== false && state !== 'paused',
    posting,
    posts_today: cleanNum(a.posts_today),
    daily_cap: cleanNum(a.daily_cap),
    views: cleanNum(a.views),
    next_slot_at: cleanStr(a.next_slot_at),
    last_checked_at: cleanStr(a.last_checked_at)
  }
}

function cleanBot(raw: unknown): BotInfo {
  if (!raw || typeof raw !== 'object') {
    return { installed: false, running: false, pid: null, posting_on: false }
  }
  const b = raw as Record<string, unknown>
  return {
    installed: b.installed === true,
    running: typeof b.running === 'boolean' ? b.running : null,
    pid: cleanNum(b.pid),
    posting_on: b.posting_on === true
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
      return {
        ok: true,
        bot: cleanBot(res.bot),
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
    async accountSigninStart(platform, accountId) {
      const args = ['--platform', platform]
      if (accountId) args.push('--id', accountId)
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
  const mockSessions = new Map<
    string,
    { platform: Platform; existingId: string | null; expectedHandle: string | null; polls: number; mode: string; channels: SigninChannel[] }
  >()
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
    async accountSigninStart(platform, accountId) {
      const sid = `si_mock_${seq++}`
      const mode = typeof window !== 'undefined' ? new URLSearchParams(window.location.search).get('ob') ?? '' : ''
      const existing = accountId ? accounts.find((a) => a.id === accountId) ?? null : null
      pendingConnect.add(sid)
      ;(pendingConnect as unknown as Map<string, unknown>)
      mockSessions.set(sid, {
        platform,
        existingId: existing?.id ?? null,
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
          error: 'Sign-in window closed before finishing. Click the platform to try again.'
        }
      }
      if (s.mode === 'offline') {
        return {
          ...base,
          status: 'error',
          progress_pct: 0,
          detail: null,
          code: 'offline',
          error: 'No supported browser is installed and Chromium cannot be downloaded while offline. Connect to the internet or install Chrome, then try again.'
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
        const handle =
          s.platform === 'youtube' ? 'Creator Shorts' : s.platform === 'instagram' ? 'creator.reels' : 'creator.tok'
        const existing = accounts.find((a) => a.platform === s.platform && handleKey(a.handle) === handleKey(handle))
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
  managed: boolean
}

export function buildAccountRows(
  accounts: Account[],
  lanes: Lane[],
  status: RawStatus | null
): AccountRowModel[] {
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
      managed: true
    }
  })

  // Keep any remote-only lanes from the owner's remote bot (second source in PLAN.md).
  for (const lane of lanes) {
    if (usedLanes.has(lane.account)) continue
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
      managed: false
    })
  }

  return rows
}
