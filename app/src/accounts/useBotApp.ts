import { useEffect, useState } from 'react'
import { getBotBridge, isPostingOn } from './bridge'
import type {
  Account,
  AccountCheckSuccess,
  BotInfo,
  BridgeAnswer,
  LlmEngine,
  Platform,
  SigninPickSuccess,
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
const PREPARING_RETRY_MS = 5000

export interface BotAppState {
  phase: 'loading' | 'ready' | 'failed'
  preparing: boolean
  bot: BotInfo
  llm: LlmEngine | null
  accounts: Account[]
  desk: RawStatus | null
  busy: string | null
  error: string | null
  postingConfirmed: boolean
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
  busy: null,
  error: null,
  postingConfirmed: readConfirmed()
}

let loadedOnce = false
let inFlight: Promise<void> | null = null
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
  patch({ bot: { ...state.bot, running: res.running, pid: res.pid } })
  await refreshBotApp()
  patch({ busy: null })
  return true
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

export async function setLlmEngine(engine: LlmEngine): Promise<boolean> {
  patch({ busy: `llm:${engine}`, error: null })
  const res = await getBotBridge().setLlm(engine)
  if (!res.ok) {
    patch({ busy: null, error: res.error })
    return false
  }
  patch({ llm: res.llm ?? engine, busy: null })
  return true
}

export async function startAccountSignin(
  platform: Platform,
  accountId?: string
): Promise<BridgeAnswer<SigninStartSuccess>> {
  // The answer belongs to the connect box that asked. Nothing about it is kept here, so a box that
  // was closed meanwhile leaves no error and no locked button behind.
  patch({ error: null })
  return getBotBridge().accountSigninStart(platform, accountId)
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
    return () => {
      listeners.delete(sync)
    }
  }, [])

  return snap
}
