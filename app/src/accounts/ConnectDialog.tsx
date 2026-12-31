import { useCallback, useEffect, useRef, useState } from 'react'
import { Sheet } from '../desk/ui'
import { ConnectSetup } from './ConnectSetup'
import { botApp, isTauriRuntime } from '../editor/bridge'
import { AccBtn as Btn } from './AccBtn'
import { formatHandle, stateLabel } from './bridge'
import type { Account, Platform, SigninChannel, SigninSessionStatus, SigninStartOptions } from './bridge'
import { AccountGuide } from './AccountGuide'
import { BetaTag, PlatformMark, platformLabel } from './PlatformMark'
import { PostingConfirmDialog } from './PostingConfirmDialog'
import {
  cancelAccountSignin,
  markPostingConfirmed,
  pickSigninChannel,
  pollAccountSignin,
  setAccountFlags,
  startAccountSignin,
  useBotApp
} from './useBotApp'

const PLATFORMS: Platform[] = ['youtube', 'instagram', 'tiktok']
const POLL_MS = 1100

interface PanelProps {
  existing?: Account | null
  switchFrom?: Account | null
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
  reconnected: boolean
  clean: boolean
  replaceId: string | null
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
function ManualConnectPanel({ existing = null, switchFrom = null, inline = false, onConnected, onDone }: PanelProps) {
  const { preparing, error } = useBotApp()
  const [session, setSession] = useState<ActiveSession | null>(null)
  const [localError, setLocalError] = useState<string | null>(null)
  const [picking, setPicking] = useState(false)
  const [showGuide, setShowGuide] = useState(false)
  const [confirmPostAccount, setConfirmPostAccount] = useState<Account | null>(null)
  const [postingEnabled, setPostingEnabled] = useState(false)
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
    async (platform: Platform, accountId?: string, opts?: SigninStartOptions) => {
      setLocalError(null)
      setPicking(false)
      setPostingEnabled(false)
      const stopped = stopSession(true)
      const mine = startRef.current
      setStarting(platform)
      await stopped
      if (startRef.current !== mine) return
      const res = await startAccountSignin(platform, accountId, opts)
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
        expectedHandle: opts?.clean || opts?.replace ? null : (existing?.handle ?? null),
        reconnected: false,
        clean: Boolean(opts?.clean || opts?.replace),
        replaceId: opts?.replace ?? null,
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
        reconnected: res.reconnected,
        clean: session.clean,
        replaceId: session.replaceId,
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
      reconnected: res.reconnected,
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

  const shownError = session?.status === 'closed'
    ? 'The sign-in window closed before sign-in finished.'
    : localError || session?.error || error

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

      {switchFrom && !session && (
        <div className="acc-status-box">
          <div className="acc-status-head">
            <PlatformMark platform={switchFrom.platform} />
            <strong>Use another {platformLabel(switchFrom.platform)} account</strong>
          </div>
          <p className="acc-wait-note">
            Opens a clean browser profile so {formatHandle(switchFrom.platform, switchFrom.handle)} does not sign in again. Posting stays off.
          </p>
          <div className="acc-connect-acts">
            <Btn
              main
              disabled={starting === switchFrom.platform || preparing}
              onClick={() => void beginSignin(switchFrom.platform, undefined, { clean: true })}
            >
              Add as new row
            </Btn>
            <Btn
              disabled={starting === switchFrom.platform || preparing}
              onClick={() => void beginSignin(switchFrom.platform, undefined, { clean: true, replace: switchFrom.id })}
            >
              Replace {formatHandle(switchFrom.platform, switchFrom.handle)}
            </Btn>
            {inline && onDone && <Btn onClick={onDone}>Cancel</Btn>}
          </div>
        </div>
      )}

      {!existing && !switchFrom && !showGuide && (!session || session.status === 'closed' || session.status === 'timeout' || session.status === 'error' || session.status === 'connected') && (
        renderPlatformButtons()
      )}

      {!session && !existing && !switchFrom && !shownError && (
        <>
          <p className="acc-connect-hint">
            Opens a browser window. Posting stays off until you turn it on. TikTok (Beta) may ask for extra login checks.
          </p>
          <div className="acc-connect-acts">
            <button
              type="button"
              className="ux-link-btn"
              onClick={() => setShowGuide((v) => !v)}
            >
              {showGuide ? 'Hide account guide' : 'No account yet?'}
            </button>
          </div>
          {showGuide && (
            <AccountGuide
              onConnectPlatform={(p) => {
                setShowGuide(false)
                void beginSignin(p)
              }}
            />
          )}
        </>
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
                : 'Detected after sign-in.'}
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
          <strong className="acc-handle">
            Connected as {formatHandle(session.account.platform, session.account.handle)}
          </strong>
          <span className="acc-wait-note">{postingEnabled ? 'Posting on.' : 'Posting off.'}</span>
          <div className="acc-connect-acts">
            {!postingEnabled && (
              <Btn main onClick={() => setConfirmPostAccount(session.account)}>
                Turn posting on
              </Btn>
            )}
            <Btn
              onClick={() =>
                void beginSignin(session.account!.platform, undefined, {
                  clean: true,
                  replace: session.reconnected || existing ? undefined : session.account!.id
                })
              }
            >
              Not this account? Switch
            </Btn>
            {!existing && !switchFrom && (
              <Btn
                onClick={() => {
                  setSession(null)
                  setPostingEnabled(false)
                }}
              >
                Connect another
              </Btn>
            )}
            {onDone && (
              <Btn main={postingEnabled} onClick={onDone}>
                Done
              </Btn>
            )}
          </div>
        </div>
      )}
      {confirmPostAccount && (
        <PostingConfirmDialog
          accounts={[confirmPostAccount]}
          busy={false}
          onConfirm={async () => {
            const target = confirmPostAccount
            setConfirmPostAccount(null)
            markPostingConfirmed()
            const ok = await setAccountFlags({ id: target.id, active: true, posting: true })
            if (ok) setPostingEnabled(true)
          }}
          onClose={() => setConfirmPostAccount(null)}
        />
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
                  existing?.platform ?? switchFrom?.platform ?? session?.platform ?? 'youtube',
                  session?.clean ? undefined : existing?.id,
                  session?.clean ? { clean: true, replace: session.replaceId ?? undefined } : undefined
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

export function ConnectPanel(props: PanelProps) {
  const [switchFrom, setSwitchFrom] = useState<Account | null>(props.switchFrom ?? null)
  const [supportsSetup, setSupportsSetup] = useState<boolean | null>(isTauriRuntime() ? null : false)
  useEffect(() => {
    if (!isTauriRuntime()) return
    let active = true
    let timer: number | undefined
    const read = async () => {
      const res = await botApp<{ ok: boolean; code?: string; attempts?: unknown[] }>('connect-run-status')
      if (!active) return
      if (!res.ok && res.code === 'bot_preparing') timer = window.setTimeout(() => void read(), 1500)
      else setSupportsSetup(res.ok && Array.isArray(res.attempts))
    }
    void read()
    return () => { active = false; window.clearTimeout(timer) }
  }, [])
  if (supportsSetup === null && !switchFrom) return <p className="acc-wait-note" role="status">Reading account setup…</p>
  if (switchFrom || !supportsSetup) {
    return <ManualConnectPanel {...props} switchFrom={switchFrom} />
  }
  return <ConnectSetup existing={props.existing} onConnected={props.onConnected} onSwitch={setSwitchFrom} onDone={props.onDone} />
}

interface DialogProps {
  existing?: Account | null
  switchFrom?: Account | null
  onClose: () => void
}

export function ConnectDialog({ existing = null, switchFrom = null, onClose }: DialogProps) {
  const title = switchFrom
    ? 'Use another account'
    : existing
      ? `Sign in to ${formatHandle(existing.platform, existing.handle)}`
      : 'Connect account'
  return (
    <Sheet title={title} wide={!existing && !switchFrom ? "wide" : undefined} onClose={onClose}>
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
            switchFrom={switchFrom}
            onDone={close}
          />
        </div>
      )}
    </Sheet>
  )
}
