import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { clean, toDesk } from './model'
import type { Desk, Phase } from './model'
import { readDesk } from './source'
import type { DeskAnswer, RawPost, RawStatus } from './types'
import type { OtherComputerStatusSuccess } from '../accounts/bridge'
import { useBotApp } from '../accounts/useBotApp'

const REREAD_MS = 3 * 60_000
/** a first start: the bot is still being set up */
const PREPARING_MS = 5_000
const FLAG = 'desk.readable'
const LAST = 'desk.last'
const SOURCE = 'desk.source'

export interface DeskFeed {
  status: RawStatus | null
  localStatus?: RawStatus | null
  otherComputer?: OtherComputerStatusSuccess | null
  desk: Desk | null
  source?: 'published' | 'local' | null
  problem: string | null
  errorCode?: string | null
  reading: boolean
  now: number
  read: () => void
  readAfterChange?: () => void
  /** shows an answer of `readDesk` that another screen asked for */
  take?: (answer: DeskAnswer) => void
  /** how the newest read went; `first` while none has ended since the start */
  phase: Phase
  /** this computer has read the bot at least once, now or on an earlier day */
  readable: boolean
}

/** BR1: remembered from earlier runs, so that the first screen never waits for the network. */
export const wasReadable = () => {
  try {
    return localStorage.getItem(FLAG) === '1'
  } catch {
    return false
  }
}

/** A read that worked is never forgotten, whatever fails later. */
function remember(status: RawStatus, source: 'published' | 'local') {
  try {
    localStorage.setItem(FLAG, '1')
    localStorage.setItem(LAST, JSON.stringify(status))
    localStorage.setItem(SOURCE, source)
  } catch {
    // no storage, or no room for the numbers: the next start then shows less
  }
}

function lastSource(): 'published' | 'local' | null {
  try {
    const v = localStorage.getItem(SOURCE)
    if (v === 'local' || v === 'published') return v
    return localStorage.getItem(LAST) ? 'published' : null
  } catch {
    return null
  }
}

/** OS2: the last good read, kept over a restart. Null when there is none or it cannot be used. */
function lastGood(): RawStatus | null {
  try {
    const v: unknown = JSON.parse(localStorage.getItem(LAST) ?? 'null')
    return typeof v === 'object' && v !== null && !Array.isArray(v) ? (v as RawStatus) : null
  } catch {
    return null
  }
}

/** One read of the bot for all screens. The last good read stays when a later one fails. */

/** Adds the sums of both bots: a number only one side knows counts as it is, and the older read time is shown. */
function addSums(mine: object | null | undefined, theirs: object | null | undefined, time: string): object | undefined {
  if (!theirs) return mine ?? undefined
  const a = (mine ?? {}) as Record<string, unknown>
  const out: Record<string, unknown> = { ...a }
  for (const [key, value] of Object.entries(theirs)) {
    const own = a[key]
    if (key === time) {
      const times = [own, value].filter((t): t is string => typeof t === 'string' && !Number.isNaN(Date.parse(t)))
      out[key] = times.sort((x, y) => Date.parse(x) - Date.parse(y))[0] ?? null
    } else if (typeof value === 'number') {
      out[key] = typeof own === 'number' ? own + value : value
    }
  }
  return out
}

function mergeOtherComputerPosts(
  raw: RawStatus | null,
  other: OtherComputerStatusSuccess | null
): RawStatus | null {
  if (!other?.configured || (!other.posts.length && !other.totals)) return raw
  const remotePosts = other.posts as unknown as RawPost[]
  const base: RawStatus = raw ? { ...raw } : { time: other.status_time ?? other.fetched_at ?? undefined }
  const existing = Array.isArray(base.posts)
    ? [...base.posts]
    : Array.isArray(base.recent_posts)
      ? [...base.recent_posts]
      : []
  const seen = new Set<string>()
  const postKey = (p: RawPost) =>
    p.url ? `u:${p.url}` : `a:${p.account ?? ''}:${p.posted_at ?? ''}:${p.id ?? ''}`
  for (const p of existing) seen.add(postKey(p))
  let added = false
  let shared = false
  for (const rp of remotePosts) {
    const k = postKey(rp)
    if (!seen.has(k)) {
      seen.add(k)
      existing.push(rp)
      added = true
    } else shared = true
  }
  // A post both bots list would count twice in the sums, so then only this bot's sums stay.
  const sums = shared ? null : other.totals
  if (!added && !sums && raw) return raw
  return {
    ...base,
    posts: existing,
    ...(sums && {
      earnings: addSums(base.earnings, sums.earnings, 'last_tracked'),
      money: addSums(base.money, sums.money, 'synced_at')
    })
  }
}

export function useDesk(): DeskFeed {
  const [raw, setRaw] = useState(lastGood)
  const [source, setSource] = useState<'published' | 'local' | null>(lastSource)
  const [problem, setProblem] = useState<string | null>(null)
  const [errorCode, setErrorCode] = useState<string | null>(null)
  const [reading, setReading] = useState(true)
  const [readable, setReadable] = useState(wasReadable)
  const [phase, setPhase] = useState<Phase>('first')
  const [now, setNow] = useState(() => Date.now())
  const busy = useRef(false)
  const again = useRef(false)
  const bot = useBotApp()

  const take = useCallback((answer: DeskAnswer) => {
    setNow(Date.now())
    if (answer.ok) {
      const src: 'published' | 'local' = answer.source === 'local' ? 'local' : 'published'
      setRaw(answer.status)
      setSource(src)
      setProblem(null)
      setErrorCode(null)
      setPhase('ok')
      setReadable(true)
      remember(answer.status, src)
    } else if (answer.error === 'bot_preparing') {
      // not a failure: the first start still builds the bot, the effect below asks again
      setErrorCode(answer.error)
    } else {
      setProblem(answer.message ?? 'The bot could not be read.')
      setErrorCode(answer.error ?? null)
      setPhase('failed')
    }
  }, [])

  const read = useCallback(async () => {
    if (busy.current) return
    busy.current = true
    setReading(true)
    let answer = await readDesk()
    // The accounts changed while this read ran: its answer is the old state.
    while (again.current) {
      again.current = false
      answer = await readDesk()
    }
    busy.current = false
    setReading(false)
    take(answer)
  }, [take])

  const readAfterChange = useCallback(() => {
    if (busy.current) again.current = true
    else void read()
  }, [read])

  useEffect(() => {
    read()
  }, [read])

  useEffect(() => {
    // a computer without the bot is asked once per start and then left alone
    if (!readable) return
    const reread = window.setInterval(() => !document.hidden && read(), REREAD_MS)
    const tick = window.setInterval(() => setNow(Date.now()), 30_000)
    return () => {
      window.clearInterval(reread)
      window.clearInterval(tick)
    }
  }, [read, readable])

  useEffect(() => {
    if (errorCode !== 'bot_preparing' || reading) return
    const retry = window.setTimeout(() => void read(), PREPARING_MS)
    return () => window.clearTimeout(retry)
  }, [errorCode, reading, read])

  // An account was connected, changed or removed in the app: read at once, not at the next round.
  const accounts = bot.phase === 'ready' ? bot.accounts.map((a) => `${a.id}:${a.state}`).join('|') : null
  const seen = useRef<string | null>(null)
  useEffect(() => {
    if (accounts === null || accounts === seen.current) return
    const known = seen.current !== null
    seen.current = accounts
    if (!known) return
    readAfterChange()
  }, [accounts, readAfterChange])

  const mergedRaw = useMemo(
    () => mergeOtherComputerPosts(raw, bot.otherComputer),
    [raw, bot.otherComputer]
  )
  const desk = useMemo(() => (mergedRaw ? toDesk(mergedRaw, now, phase) : null), [mergedRaw, now, phase])
  const status = useMemo(() => mergedRaw && clean(mergedRaw), [mergedRaw])
  const localRaw = source === 'local' ? raw : bot.desk
  const localStatus = useMemo(() => localRaw && clean(localRaw), [localRaw])
  return { status, localStatus, otherComputer: bot.otherComputer, desk, source, phase, problem, errorCode, reading, now, read, readAfterChange, take, readable }
}
