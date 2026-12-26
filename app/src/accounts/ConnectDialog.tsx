import { useCallback, useEffect, useRef, useState } from 'react'
import { Sheet } from '../desk/ui'
import { AccBtn as Btn } from './AccBtn'
import { formatHandle, stateLabel } from './bridge'
import type { Account, Platform, SigninChannel, SigninSessionStatus } from './bridge'
import { BetaTag, PlatformMark, platformLabel } from './PlatformMark'
import {
  cancelAccountSignin,
  pickSigninChannel,
  pollAccountSignin,
  startAccountSignin,
  useBotApp
} from './useBotApp'

const PLATFORMS: Platform[] = ['youtube', 'instagram', 'tiktok']
const POLL_MS = 1100

interface PanelProps {
  existing?: Account | null
  inline?: boolean
  onConnected?: (account: Account) => void
  onDone?: () => void
}

interface ActiveSession {
  id: string
  platform: Platform
  status: SigninSessionStatus
  progressPct: number | null
  detail: string | null
  channels: SigninChannel[]
  account: Account | null
  handleSeen: string | null
  expectedHandle: string | null
  error: string | null
  code: string | null
}

/**
 * One-click handleless sign-in flow (OB2, OB3, OB4, OB5, OB6):
 * - Clicking YouTube, Instagram, or TikTok opens a real browser window with no handle typed first.
 * - Polls automatically until signed in, reads the real handle from the page, saves with posting off.
 * - Surfaces one-time Chromium download progress, YouTube multi-channel choice, closed window,
 *   offline errors, and wrong_account mismatches honestly.
 * - Never renders a password input.
 */
export function ConnectPanel({ existing = null, inline = false, onConnected, onDone }: PanelProps) {
  const { preparing, error } = useBotApp()
  const [session, setSession] = useState<ActiveSession | null>(null)
  const [localError, setLocalError] = useState<string | null>(null)
  const [picking, setPicking] = useState(false)
  const [starting, setStarting] = useState<Platform | null>(null)
  const activeIdRef = useRef<string | null>(null)
  // Counts up on every start, cancel and close: a start that answers after that is not wanted any more.
  const startRef = useRef(0)
  const onConnectedRef = useRef(onConnected)
  onConnectedRef.current = onConnected

  const stopSession = useCallback(async (cancelRemote: boolean) => {
    startRef.current += 1
    const sid = activeIdRef.current
    activeIdRef.current = null
    if (cancelRemote && sid) {
      await cancelAccountSignin(sid)
    }
  }, [])

  const beginSignin = useCallback(
    async (platform: Platform, accountId?: string) => {
      setLocalError(null)
      setPicking(false)
      const stopped = stopSession(true)
      const mine = startRef.current
      setStarting(platform)
      await stopped
      if (startRef.current !== mine) return
      const res = await startAccountSignin(platform, accountId)
      if (startRef.current !== mine) {
        if (res.ok) void cancelAccountSignin(res.session_id)
        return
      }
      setStarting(null)
      if (!res.ok) {
        setLocalError(res.error)
        return
      }
      activeIdRef.current = res.session_id
      setSession({
        id: res.session_id,
        platform: res.platform,
        status: res.status,
        progressPct: res.status === 'downloading_browser' ? 5 : 100,
        detail: res.detail,
        channels: [],
        account: null,
        handleSeen: null,
        expectedHandle: existing?.handle ?? null,
        error: null,
        code: null
      })
    },
    [existing?.handle, stopSession]
  )

  // Re-auth on an existing row starts immediately in one click (OB6).
  useEffect(() => {
    if (!existing) return
    void beginSignin(existing.platform, existing.id)
    return () => {
      void stopSession(true)
    }
  }, [existing, beginSignin, stopSession])

  // Clean up any in-flight sign-in watcher if panel unmounts while waiting.
  useEffect(() => {
    return () => {
      startRef.current += 1
      const sid = activeIdRef.current
      if (sid) {
        activeIdRef.current = null
        void cancelAccountSignin(sid)
      }
    }
  }, [])

  // Auto-poll while downloading browser, opening, or waiting for the user to finish signing in.
  useEffect(() => {
    if (!session) return
    if (
      session.status !== 'downloading_browser' &&
      session.status !== 'opening' &&
      session.status !== 'waiting'
    ) {
      return
    }
    let alive = true
    const sid = session.id
    const tick = async () => {
      const res = await pollAccountSignin(sid)
      if (!alive || activeIdRef.current !== sid) return
      if (!res.ok) {
        setLocalError(res.error)
        setSession(null)
        activeIdRef.current = null
        return
      }
      const next: ActiveSession = {
        id: sid,
        platform: res.platform,
        status: res.status,
        progressPct: res.progress_pct,
        detail: res.detail,
        channels: res.channels,
        account: res.account,
        handleSeen: res.handle_seen,
        expectedHandle: res.expected_handle,
        error: res.error,
        code: res.code
      }
      setSession(next)
      if (res.status === 'connected') {
        activeIdRef.current = null
        if (res.account) onConnectedRef.current?.(res.account)
      } else if (
        res.status === 'wrong_account' ||
        res.status === 'closed' ||
        res.status === 'timeout' ||
        res.status === 'error' ||
        res.status === 'cancelled'
      ) {
        activeIdRef.current = null
      }
    }
    const timer = window.setInterval(() => void tick(), POLL_MS)
    const first = window.setTimeout(() => void tick(), 350)
    return () => {
      alive = false
      window.clearInterval(timer)
      window.clearTimeout(first)
    }
  }, [session?.id, session?.status])

  const chooseChannel = async (ch: SigninChannel) => {
    if (!session) return
    setLocalError(null)
    setPicking(true)
    const res = await pickSigninChannel(session.id, ch.channel_id, ch.handle)
    if (activeIdRef.current !== session.id) return
    setPicking(false)
    if (!res.ok) {
      setLocalError(res.error)
      return
    }
    activeIdRef.current = null
    setSession({
      ...session,
      status: 'connected',
      account: res.account,
      handleSeen: res.account.handle,
      detail: 'Connected.',
      error: null
    })
    onConnectedRef.current?.(res.account)
  }

  const cancelNow = async () => {
    setStarting(null)
    setPicking(false)
    await stopSession(true)
    setSession(null)
    setLocalError(null)
  }

  const shownError = localError || session?.error || error

  const renderPlatformButtons = () => (
    <div className="acc-plat-row" role="group" aria-label="Connect a platform">
      {PLATFORMS.map((p) => (
        <button
          key={p}
          type="button"
          className="acc-plat-btn"
          disabled={starting === p || preparing}
          onClick={() => void beginSignin(p)}
        >
          <PlatformMark platform={p} />
          <span>{platformLabel(p)}</span>
          <BetaTag platform={p} />
        </button>
      ))}
    </div>
  )

  return (
    <div className={inline ? 'acc-connect acc-connect-inline' : 'acc-connect'}>
      {preparing && (
        <p className="acc-wait-note" role="status">
          Preparing posting engine...
        </p>
      )}

      {!existing && (!session || session.status === 'closed' || session.status === 'timeout' || session.status === 'error' || session.status === 'connected') && (
        renderPlatformButtons()
      )}

      {!session && !existing && !shownError && (
        <p className="acc-connect-hint">
          Opens a browser window. Posting stays off until you turn it on.
        </p>
      )}

      {session?.status === 'downloading_browser' && (
        <div className="acc-status-box" role="status">
          <div className="acc-status-head">
            <PlatformMark platform={session.platform} />
            <strong>{session.detail || 'Downloading Chromium (one-time)...'}</strong>
          </div>
          <div className="ob-bar" role="progressbar" aria-valuenow={session.progressPct ?? 0} aria-valuemin={0} aria-valuemax={100}>
            <div className="ob-bar-fill" style={{ width: `${Math.max(4, Math.min(100, session.progressPct ?? 5))}%` }} />
          </div>
          <div className="acc-connect-acts">
            <Btn onClick={() => void cancelNow()}>Cancel</Btn>
          </div>
        </div>
      )}

      {(session?.status === 'opening' || session?.status === 'waiting') && (
        <div className="acc-status-box" role="status">
          <div className="acc-status-head">
            <PlatformMark platform={session.platform} />
            <strong>
              {session.status === 'opening'
                ? `Opening ${platformLabel(session.platform)}...`
                : `Browser window open. Finish signing in on ${platformLabel(session.platform)}.`}
            </strong>
          </div>
          <p className="acc-wait-note">
            {existing
              ? `Sign in as ${formatHandle(existing.platform, existing.handle)}. Detected automatically.`
              : session.detail && !session.detail.startsWith('Browser window open')
                ? session.detail
                : 'Detected automatically once you sign in.'}
          </p>
          <div className="acc-connect-acts">
            <Btn onClick={() => void cancelNow()}>Cancel</Btn>
          </div>
        </div>
      )}

      {session?.status === 'pick_channel' && (
        <div className="acc-status-box" role="region" aria-label="Pick a YouTube channel">
          <div className="acc-status-head">
            <PlatformMark platform="youtube" />
            <strong>Pick a channel</strong>
          </div>
          <ul className="ob-channels">
            {session.channels.map((ch) => (
              <li key={ch.channel_id}>
                <button
                  type="button"
                  className="ob-channel-btn"
                  disabled={picking}
                  onClick={() => void chooseChannel(ch)}
                >
                  <span className="ob-channel-title">{ch.title || ch.handle}</span>
                  <span className="ob-channel-handle">@{ch.handle.replace(/^@+/, '')}</span>
                </button>
              </li>
            ))}
          </ul>
          <div className="acc-connect-acts">
            <Btn onClick={() => void cancelNow()}>Cancel</Btn>
          </div>
        </div>
      )}

      {session?.status === 'connected' && session.account && (
        <div className="acc-check-result acc-tone-ok" role="status">
          <span className="acc-badge acc-tone-ok">
            <span className="acc-dot" aria-hidden="true" />
            {stateLabel({ state: 'connected', active: true })}
          </span>
          <strong className="acc-handle">{formatHandle(session.account.platform, session.account.handle)}</strong>
          <span className="acc-wait-note">Posting off.</span>
          {onDone && (
            <div className="acc-connect-acts">
              <Btn main onClick={onDone}>
                Done
              </Btn>
            </div>
          )}
        </div>
      )}

      {session?.status === 'wrong_account' && (
        <div className="acc-check-result acc-tone-bad" role="alert">
          <span className="acc-badge acc-tone-bad">
            <span className="acc-dot" aria-hidden="true" />
            {stateLabel({ state: 'wrong_account', active: true })}
          </span>
          <p className="acc-wait-note">
            {session.error ||
              `Signed in as ${session.handleSeen ? '@' + session.handleSeen : 'another account'}. Posting stays off.`}
          </p>
          <div className="acc-connect-acts">
            <Btn
              main
              onClick={() =>
                void beginSignin(
                  existing?.platform ?? session.platform,
                  existing?.id
                )
              }
            >
              Try again
            </Btn>
            {onDone && <Btn onClick={onDone}>Close</Btn>}
          </div>
        </div>
      )}

      {shownError && session?.status !== 'wrong_account' && (
        <div className="acc-inline-err" role="alert">
          <span>{shownError}</span>
          {(existing || session?.status === 'closed' || session?.status === 'timeout' || session?.status === 'error') && (
            <Btn
              onClick={() =>
                void beginSignin(
                  existing?.platform ?? session?.platform ?? 'youtube',
                  existing?.id
                )
              }
            >
              Try again
            </Btn>
          )}
        </div>
      )}
    </div>
  )
}

interface DialogProps {
  existing?: Account | null
  onClose: () => void
}

export function ConnectDialog({ existing = null, onClose }: DialogProps) {
  const title = existing
    ? `Sign in to ${formatHandle(existing.platform, existing.handle)}`
    : 'Connect account'
  return (
    <Sheet title={title} onClose={onClose}>
      {(close) => (
        <div className="acc-sheet">
          <div className="acc-sheet-head">
            <h2>{title}</h2>
            <Btn onClick={close} aria-label="Close">
              Close
            </Btn>
          </div>
          <ConnectPanel
            existing={existing}
            onDone={close}
          />
        </div>
      )}
    </Sheet>
  )
}
