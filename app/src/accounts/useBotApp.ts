import { engineChoice } from './engineChoice'
import { useEffect, useState } from 'react'
import { listen } from '@tauri-apps/api/event'
import { getBotBridge, isPostingOn } from './bridge'
import type {
  Account,
  AccountCheckSuccess,
  AccountGuideSuccess,
  AccountRefreshHandleSuccess,
  AdlabelFixSuccess,
  AdlabelStatusSuccess,
  BotInfo,
  BotNextSuccess,
  BridgeAnswer,
  CleanPreviewSuccess,
  CleanRunSuccess,
  DeleteAllSuccess,
  LimitsConfig,
  LimitsSuccess,
  LlmEngine,
  Platform,
  OtherComputerMoveHereSuccess,
  OtherComputerStatusSuccess,
  SigninPickSuccess,
  SigninStartOptions,
  SigninStartSuccess,
  SigninStatusSuccess
} from './bridge'
import type { RawStatus } from '../desk/types'

/**
 * Shared client store over `bridge.ts` so the header bot control (Shell),
 * Home accounts table, and Onboarding always see the same live state without
 * threading props through App.tsx.
 */

const POSTING_CONFIRMED_KEY = 'accounts.postingConfirmed'
const OTHER_COMPUTER_CACHE_KEY = 'accounts.otherComputer.last'
const PREPARING_RETRY_MS = 5000
const OTHER_COMPUTER_QUIET_MS = 5 * 60_000

export interface BotAppState {
  phase: 'loading' | 'ready' | 'failed'
  preparing: boolean
  bot: BotInfo
  llm: LlmEngine | null
  accounts: Account[]
  desk: RawStatus | null
  otherComputer: OtherComputerStatusSuccess | null
  otherComputerBusy: boolean
  busy: string | null
  error: string | null
  postingConfirmed: boolean
}

function readCachedOtherComputer(): OtherComputerStatusSuccess | null {
  try {
    if (typeof window === 'undefined') return null
    const raw = window.localStorage.getItem(OTHER_COMPUTER_CACHE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as OtherComputerStatusSuccess
    return parsed && typeof parsed === 'object' && parsed.ok === true && parsed.configured === true ? parsed : null
  } catch {
    return null
  }
}

function saveCachedOtherComputer(next: OtherComputerStatusSuccess | null) {
  try {
    if (typeof window === 'undefined') return
    if (next && next.configured) {
      window.localStorage.setItem(OTHER_COMPUTER_CACHE_KEY, JSON.stringify(next))
    } else {
      window.localStorage.removeItem(OTHER_COMPUTER_CACHE_KEY)
    }
  } catch {
    // ignore storage errors
  }
}

function readConfirmed(): boolean {
  try {
    return typeof window !== 'undefined' && window.localStorage.getItem(POSTING_CONFIRMED_KEY) === '1'
  } catch {
    return false
  }
}

function saveConfirmed() {
  try {
    if (typeof window !== 'undefined') {
      window.localStorage.setItem(POSTING_CONFIRMED_KEY, '1')
    }
  } catch {
    // ignore storage errors
  }
}

let state: BotAppState = {
  phase: 'loading',
  preparing: false,
  bot: { installed: false, running: false, pid: null, posting_on: false },
  llm: null,
  accounts: [],
  desk: null,
  otherComputer: readCachedOtherComputer(),
  otherComputerBusy: false,
  busy: null,
  error: null,
  postingConfirmed: readConfirmed()
}

let loadedOnce = false
let inFlight: Promise<void> | null = null
let otherInFlight: Promise<void> | null = null
let otherForced = false
let otherLoadedOnce = false
const listeners = new Set<() => void>()

function emit() {
  for (const fn of listeners) fn()
}

function patch(next: Partial<BotAppState>) {
  state = { ...state, ...next }
  emit()
}

export async function refreshBotApp(): Promise<void> {
  if (inFlight) return inFlight
  inFlight = (async () => {
    const res = await getBotBridge().status()
    // The first start builds the bot: keep reading until it is there.
    if (!res.ok && res.code === 'bot_preparing') {
      patch({ phase: loadedOnce ? 'ready' : 'loading', preparing: true, error: null })
      setTimeout(() => void refreshBotApp(), PREPARING_RETRY_MS)
      return
    }
    if (!res.ok) {
      patch({
        phase: loadedOnce ? 'ready' : 'failed',
        preparing: false,
        error: res.error
      })
      return
    }
    loadedOnce = true
    patch({
      phase: 'ready',
      preparing: false,
      bot: res.bot,
      llm: res.llm,
      accounts: res.accounts,
      desk: res.desk,
      error: null
    })
    if (!otherLoadedOnce) {
      void refreshOtherComputer(false)
    }
  })().finally(() => {
    inFlight = null
  })
  return inFlight
}

/** A status read that began before an action answers with the old state: wait for it, then read again. */
async function settleReads(): Promise<void> {
  if (inFlight) await inFlight
}

export function clearBotAppError() {
  patch({ error: null })
}

export function markPostingConfirmed() {
  saveConfirmed()
  patch({ postingConfirmed: true })
}

export function needsFirstPostingConfirm(targetAccountId?: string): boolean {
  if (!state.postingConfirmed) return true
  const currentlyOn = state.accounts.filter((a) => isPostingOn(a))
  if (targetAccountId && currentlyOn.length === 0) return true
  return false
}

export async function startBot(): Promise<boolean> {
  patch({ busy: 'bot', error: null })
  const res = await getBotBridge().botStart()
  if (!res.ok) {
    patch({ busy: null, error: res.error })
    return false
  }
  await settleReads()
  // What the action answered stands even when the read after it fails.
  patch({ bot: { ...state.bot, running: res.running, pid: res.pid } })
  await refreshBotApp()
  patch({ busy: null })
  return true
}

export async function stopBot(): Promise<boolean> {
  patch({ busy: 'bot', error: null })
  const res = await getBotBridge().botStop()
  if (!res.ok) {
    patch({ busy: null, error: res.error })
    return false
  }
  await settleReads()
  // What the action answered stands even when the read after it fails.
  patch({ bot: { ...state.bot, running: res.running, pid: res.pid, paused_by_hand: false } })
  await refreshBotApp()
  patch({ busy: null })
  return true
}

export async function pauseBot(): Promise<boolean> {
  const bridge = getBotBridge()
  if (!bridge.botPause) {
    patch({ error: 'Pause is not supported by this bot version.' })
    return false
  }
  patch({ busy: 'bot', error: null })
  const res = await bridge.botPause()
  if (!res.ok) {
    patch({ busy: null, error: res.error })
    return false
  }
  patch({ bot: { ...state.bot, paused_by_hand: true } })
  await settleReads()
  await refreshBotApp()
  patch({ busy: null })
  return true
}

export async function resumeBot(): Promise<boolean> {
  const bridge = getBotBridge()
  if (!bridge.botResume) {
    patch({ error: 'Resume is not supported by this bot version.' })
    return false
  }
  patch({ busy: 'bot', error: null })
  const res = await bridge.botResume()
  if (!res.ok) {
    patch({ busy: null, error: res.error })
    return false
  }
  patch({ bot: { ...state.bot, paused_by_hand: false } })
  await settleReads()
  await refreshBotApp()
  patch({ busy: null })
  return true
}

export async function resumeAccount(account: string): Promise<boolean> {
  const bridge = getBotBridge()
  if (!bridge.accountResume) {
    patch({ error: 'Account resume is not supported by this bot version.' })
    return false
  }
  patch({ busy: `resume:${account}`, error: null })
  const res = await bridge.accountResume(account)
  if (!res.ok) {
    patch({ busy: null, error: res.error })
    return false
  }
  await settleReads()
  await refreshBotApp()
  patch({ busy: null })
  return true
}

export async function getLimits(): Promise<BridgeAnswer<LimitsSuccess>> {
  const bridge = getBotBridge()
  if (!bridge.limitsGet) return { ok: false, code: 'unsupported', error: 'Limits are unavailable.' }
  return bridge.limitsGet()
}

export async function saveLimits(
  change: Partial<Omit<LimitsConfig, 'ranges'>>
): Promise<BridgeAnswer<LimitsSuccess>> {
  const bridge = getBotBridge()
  if (!bridge.limitsSet) return { ok: false, code: 'unsupported', error: 'Limits are unavailable.' }
  return bridge.limitsSet(change)
}

export async function getAdlabelStatus(): Promise<BridgeAnswer<AdlabelStatusSuccess>> {
  const bridge = getBotBridge()
  if (!bridge.adlabelStatus) return { ok: false, code: 'unsupported', error: 'Ad-label check is unavailable.' }
  return bridge.adlabelStatus()
}

export async function fixAdlabels(limit?: number): Promise<BridgeAnswer<AdlabelFixSuccess>> {
  const bridge = getBotBridge()
  if (!bridge.adlabelFix) return { ok: false, code: 'unsupported', error: 'Ad-label fix is unavailable.' }
  return bridge.adlabelFix(limit)
}

export async function previewClean(): Promise<BridgeAnswer<CleanPreviewSuccess>> {
  const bridge = getBotBridge()
  if (!bridge.cleanPreview) return { ok: false, code: 'unsupported', error: 'Cleanup preview is unavailable.' }
  return bridge.cleanPreview()
}

export async function runClean(): Promise<BridgeAnswer<CleanRunSuccess>> {
  const bridge = getBotBridge()
  if (!bridge.cleanRun) return { ok: false, code: 'unsupported', error: 'Cleanup is unavailable.' }
  return bridge.cleanRun()
}

export async function deleteEverything(confirm: string): Promise<BridgeAnswer<DeleteAllSuccess>> {
  const bridge = getBotBridge()
  if (!bridge.deleteAll) return { ok: false, code: 'unsupported', error: 'Delete all is unavailable.' }
  const res = await bridge.deleteAll(confirm)
  if (res.ok) {
    await settleReads()
    await refreshBotApp()
  }
  return res
}

export async function getAccountGuide(platform?: Platform): Promise<BridgeAnswer<AccountGuideSuccess>> {
  const bridge = getBotBridge()
  if (!bridge.accountGuide) return { ok: false, code: 'unsupported', error: 'Guide unavailable.' }
  return bridge.accountGuide(platform)
}

export async function addAccount(input: {
  platform: Platform
  handle: string
  channelId?: string
}): Promise<Account | null> {
  patch({ busy: 'add', error: null })
  const res = await getBotBridge().accountAdd(input)
  if (!res.ok) {
    patch({ busy: null, error: res.error })
    return null
  }
  await settleReads()
  await refreshBotApp()
  patch({ busy: null })
  return res.account
}

export async function connectAccount(id: string): Promise<boolean> {
  patch({ busy: `connect:${id}`, error: null })
  const res = await getBotBridge().accountConnect(id)
  if (!res.ok) {
    patch({ busy: null, error: res.error })
    return false
  }
  patch({ busy: null })
  return true
}

export async function checkAccount(id: string): Promise<AccountCheckSuccess | null> {
  patch({ busy: `check:${id}`, error: null })
  const res = await getBotBridge().accountCheck(id)
  if (!res.ok) {
    patch({ busy: null, error: res.error })
    return null
  }
  await settleReads()
  await refreshBotApp()
  patch({ busy: null })
  return res
}

export async function setAccountFlags(input: {
  id: string
  active: boolean
  posting: boolean
}): Promise<boolean> {
  patch({ busy: `set:${input.id}`, error: null })
  const res = await getBotBridge().accountSet(input)
  if (!res.ok) {
    patch({ busy: null, error: res.error })
    return false
  }
  if (res.account) {
    patch({
      accounts: state.accounts.map((a) => (a.id === input.id ? res.account! : a))
    })
  }
  await settleReads()
  await refreshBotApp()
  patch({ busy: null })
  return true
}

/** Apply the dialog's choices only to the accounts it showed. */
export async function applyPostingChoices(
  listed: Account[],
  selectedIds: string[],
  start = false
): Promise<boolean> {
  for (const shown of listed) {
    const acc = state.accounts.find((a) => a.id === shown.id)
    if (!acc) {
      patch({ error: `@${shown.handle.replace(/^@/, '')} is no longer connected.` })
      return false
    }
    const posting = selectedIds.includes(acc.id)
    const active = posting && start ? true : acc.active
    if (start && !posting && !acc.active) continue // it is paused and posts nothing: left as it is
    // A wrong-account response masks the stored switch, so write the choice explicitly.
    if (acc.state !== 'wrong_account' && posting === acc.posting && active === acc.active) continue
    if (!(await setAccountFlags({ id: acc.id, active, posting }))) {
      patch({ error: `@${acc.handle.replace(/^@/, '')}: ${state.error ?? 'Could not change posting.'}` })
      return false
    }
  }
  if (start && !(await startBot())) return false
  markPostingConfirmed()
  return true
}

export async function removeAccount(id: string, purge = false): Promise<boolean> {
  patch({ busy: `remove:${id}`, error: null })
  const res = await getBotBridge().accountRemove(id, purge)
  if (!res.ok) {
    patch({ busy: null, error: res.error })
    return false
  }
  patch({
    accounts: state.accounts.filter((a) => a.id !== id)
  })
  await settleReads()
  await refreshBotApp()
  patch({ busy: null })
  return true
}

/** `newest` is false when the person chose again meanwhile: the answer is then not for the screen. */
export async function setLlmEngine(engine: LlmEngine): Promise<{ ok: boolean; newest: boolean }> {
  patch({ busy: `llm:${engine}`, error: null })
  const { answer: res, newest } = await engineChoice(() => getBotBridge().setLlm(engine))
  if (newest) patch(res.ok ? { llm: res.llm ?? engine, busy: null } : { busy: null, error: res.error })
  return { ok: res.ok, newest }
}

export async function refreshAccountHandle(
  id: string
): Promise<BridgeAnswer<AccountRefreshHandleSuccess>> {
  const bridge = getBotBridge()
  if (!bridge.accountRefreshHandle) {
    return { ok: false, code: 'unsupported', error: 'Update username is not supported by this bot version.' }
  }
  patch({ busy: `refresh-handle:${id}`, error: null })
  const res = await bridge.accountRefreshHandle(id)
  if (!res.ok) {
    patch({ busy: null, error: res.error })
    return res
  }
  await settleReads()
  await refreshBotApp()
  patch({ busy: null })
  return res
}

export async function refreshOtherComputer(force = false): Promise<OtherComputerStatusSuccess | null> {
  const bridge = getBotBridge()
  if (!bridge.otherComputerStatus) return null
  if (otherInFlight) {
    if (!force || otherForced) {
      await otherInFlight
      return state.otherComputer
    }
    await otherInFlight
    return refreshOtherComputer(true)
  }
  otherForced = force
  if (force) patch({ otherComputerBusy: true })
  const run = (async () => {
    const res = await bridge.otherComputerStatus!(force)
    otherLoadedOnce = true
    if (!res.ok) {
      // AC8: never blank the last cached copy when offline or unreachable.
      if (state.otherComputer) {
        const kept = { ...state.otherComputer, offline: true, refresh_error: res.error }
        saveCachedOtherComputer(kept)
        patch({ otherComputerBusy: false, otherComputer: kept })
      } else {
        patch({ otherComputerBusy: false })
      }
      return
    }
    if (!res.configured) {
      saveCachedOtherComputer(null)
      patch({ otherComputer: res, otherComputerBusy: false })
      return
    }
    const last = state.otherComputer
    const sameSource = last?.configured && JSON.stringify(last.source) === JSON.stringify(res.source)
    const keepOffline = res.offline || (!res.refreshed && sameSource && last.offline)
    // A quiet response can come from the cache immediately after a failed fetch.
    const kept = keepOffline ? {
      ...res,
      offline: true,
      refresh_error: res.refresh_error ?? (sameSource ? last.refresh_error : null),
      ...(sameSource && !res.posts.length && !res.totals && (last.posts.length > 0 || last.totals) && {
        fetched_at: last.fetched_at,
        status_time: last.status_time,
        accounts: res.accounts.length ? res.accounts : last.accounts,
        posts: last.posts,
        totals: last.totals
      })
    } : res
    saveCachedOtherComputer(kept)
    patch({ otherComputer: kept, otherComputerBusy: false })
  })().finally(() => {
    otherInFlight = null
  })
  otherInFlight = run
  await run
  return state.otherComputer
}

export async function setOtherComputerSource(input: {
  kind: 'git' | 'folder'
  name: string
  url?: string
  branch?: string
  path?: string
}): Promise<BridgeAnswer<OtherComputerStatusSuccess>> {
  const bridge = getBotBridge()
  if (!bridge.otherComputerSet) {
    return { ok: false, code: 'unsupported', error: 'Other computer status is not supported by this bot version.' }
  }
  patch({ otherComputerBusy: true, error: null })
  const res = await bridge.otherComputerSet(input)
  if (!res.ok) {
    patch({ otherComputerBusy: false, error: res.error })
    return res
  }
  otherLoadedOnce = true
  saveCachedOtherComputer(res)
  patch({ otherComputer: res, otherComputerBusy: false })
  await settleReads()
  await refreshBotApp()
  return res
}

export async function clearOtherComputerSource(): Promise<boolean> {
  const bridge = getBotBridge()
  if (!bridge.otherComputerClear) return false
  patch({ otherComputerBusy: true, error: null })
  const res = await bridge.otherComputerClear()
  if (!res.ok) {
    patch({ otherComputerBusy: false, error: res.error })
    return false
  }
  saveCachedOtherComputer(null)
  patch({ otherComputer: res, otherComputerBusy: false })
  await settleReads()
  await refreshBotApp()
  return true
}

export async function moveAccountHere(id: string): Promise<BridgeAnswer<OtherComputerMoveHereSuccess>> {
  const bridge = getBotBridge()
  if (!bridge.otherComputerMoveHere) {
    return { ok: false, code: 'unsupported', error: 'Move account is not supported by this bot version.' }
  }
  patch({ busy: `move:${id}`, error: null })
  const res = await bridge.otherComputerMoveHere(id)
  if (!res.ok) {
    patch({ busy: null, error: res.error })
    return res
  }
  await settleReads()
  await refreshBotApp()
  patch({ busy: null })
  return res
}

export async function startAccountSignin(
  platform: Platform,
  accountId?: string,
  opts?: SigninStartOptions
): Promise<BridgeAnswer<SigninStartSuccess>> {
  // The answer belongs to the connect box that asked. Nothing about it is kept here, so a box that
  // was closed meanwhile leaves no error and no locked button behind.
  patch({ error: null })
  return getBotBridge().accountSigninStart(platform, accountId, opts)
}

export async function pollAccountSignin(sessionId: string): Promise<BridgeAnswer<SigninStatusSuccess>> {
  const res = await getBotBridge().accountSigninStatus(sessionId)
  if (res.ok && (res.status === 'connected' || res.status === 'wrong_account')) {
    await settleReads()
    await refreshBotApp()
  }
  return res
}

export async function pickSigninChannel(
  sessionId: string,
  channelId: string,
  handle?: string
): Promise<BridgeAnswer<SigninPickSuccess>> {
  // Like the start: the answer belongs to the box that asked, nothing of it is kept here.
  patch({ error: null })
  const res = await getBotBridge().accountSigninPick(sessionId, channelId, handle)
  if (res.ok) {
    await settleReads()
    await refreshBotApp()
  }
  return res
}

export async function cancelAccountSignin(sessionId: string): Promise<void> {
  await getBotBridge().accountSigninCancel(sessionId)
}

export function useBotApp(): BotAppState {
  const [snap, setSnap] = useState<BotAppState>(state)

  useEffect(() => {
    const sync = () => setSnap(state)
    listeners.add(sync)
    if (!loadedOnce && !inFlight) {
      void refreshBotApp()
    } else {
      sync()
    }
    let unlisten: (() => void) | null = null
    let disposed = false
    if (typeof window !== 'undefined' && '__TAURI_INTERNALS__' in window) {
      void listen('bot-restart-updated', () => {
        void refreshBotApp()
      }).then((stop) => {
        if (disposed) stop()
        else unlisten = stop
      }).catch(() => {})
    }
    const timer =
      typeof window !== 'undefined'
        ? window.setInterval(() => {
            if (typeof document !== 'undefined' && document.hidden) return
            // the bot can start or stop without this window, so its state is read again too
            void refreshBotApp()
            if (state.otherComputer?.configured) {
              void refreshOtherComputer(false)
            }
          }, OTHER_COMPUTER_QUIET_MS)
        : null
    return () => {
      disposed = true
      if (unlisten) unlisten()
      listeners.delete(sync)
      if (timer !== null) window.clearInterval(timer)
    }
  }, [])

  return snap
}

export async function fetchBotNext(): Promise<BridgeAnswer<BotNextSuccess>> {
  const bridge = getBotBridge()
  if (!bridge.botNext) return { ok: false, code: 'unsupported', error: 'Agent setup info unavailable.' }
  return bridge.botNext()
}
