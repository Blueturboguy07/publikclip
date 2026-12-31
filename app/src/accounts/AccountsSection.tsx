import { useState } from 'react'
import { fmtAge, fmtCount, fmtSlot, isShort, meter, newest, partWords, STATE_WORDS, whenOf } from '../desk/model'
import type { Post } from '../desk/model'
import { ReachDetails, ReachMark, reachLabel, reachViews } from '../desk/reach'
import { Meter, needWords, State, Thumb } from '../desk/ui'
import { AccBtn as Btn } from './AccBtn'
import { canPost, isPostingOn, stateLabel, stateTone } from './bridge'
import type { Account, AccountRowModel } from './bridge'
import { openSettings } from '../components/settingsStore'
import { AccountGuideDialog } from './AccountGuide'
import { ConnectDialog } from './ConnectDialog'
import { DisconnectDialog } from './DisconnectDialog'
import { OtherComputerDialog } from './OtherComputerDialog'
import { BetaTag, PlatformMark, platformLabel } from './PlatformMark'
import { PostingConfirmDialog } from './PostingConfirmDialog'
import { RowMoreMenu } from './RowMoreMenu'
import type { RowMenuItem } from './RowMoreMenu'
import {
  clearBotAppError,
  clearOtherComputerSource,
  applyPostingChoices,
  moveAccountHere,
  needsFirstPostingConfirm,
  refreshAccountHandle,
  refreshOtherComputer,
  removeAccount,
  resumeAccount,
  setAccountFlags,
  setOtherComputerSource,
  useBotApp
} from './useBotApp'
import './accounts.css'

const PER_LANE = 3

function PostTile({
  post,
  top,
  now,
  onOpen
}: {
  post: Post
  top: number
  now: number
  onOpen: (p: Post) => void
}) {
  const need = isShort(post) ? `of ${needWords(post.need, post.needExact)} views needed` : null
  const views = post.views === null ? 'No views read yet' : `${fmtCount(post.views)} ${need ?? (post.views === 1 ? 'view' : 'views')}`
  const name = post.campaign ?? post.title
  return (
    <button
      type="button"
      className="dk-tile acc-tile"
      onClick={() => onOpen(post)}
      aria-label={`${post.campaign ?? post.title ?? STATE_WORDS[post.state]}, ${views}, ${STATE_WORDS[post.state]}, ${post.postedAt || !post.triedAt ? 'posted' : 'tried'} ${fmtAge(whenOf(post), now)}`}
    >
      {post.thumb && <Thumb src={post.thumb} fallbacks={post.thumbFallbacks} platform={post.platform} />}
      <span className="dk-tile-text">
        <span className={post.views === null ? 'dk-tile-views dk-none' : 'dk-tile-views'}>
          {post.views === null ? 'Not read' : fmtCount(post.views)}
        </span>
        {need ? <span className="dk-tile-need">{need}</span> : post.views !== null && <Meter part={meter(post.views, top)} />}
        {name && <span className="dk-tile-campaign">{name}</span>}
        <State state={post.state} />
        <small>{fmtAge(whenOf(post), now)}</small>
      </span>
    </button>
  )
}

function fmtAgeMinutes(mins: number): string {
  if (mins < 60) return `${mins}m`
  const h = Math.floor(mins / 60)
  const m = mins % 60
  if (h < 24) return m > 0 ? `${h}h ${m}m` : `${h}h`
  const d = Math.floor(h / 24)
  return `${d}d`
}

function nextPostText(row: AccountRowModel, now: number): { main: string; sub: string | null; why: string | null; dim: boolean } {
  if (row.remoteComputer) {
    if (row.lastPostAt) return { main: `Last ${fmtAge(row.lastPostAt, now)}`, sub: null, why: null, dim: false }
    return { main: 'No posts yet', sub: null, why: null, dim: true }
  }
  if (row.nextPosting && !row.nextSlotAt) return { main: 'Due now', sub: row.nextClip, why: row.nextWhy, dim: false }
  if (row.nextSlotAt) return { main: fmtSlot(row.nextSlotAt, now), sub: row.nextClip, why: row.nextWhy, dim: false }
  if (row.nextWhy) return { main: row.nextWhy, sub: row.nextClip, why: null, dim: true }
  if (!row.active) return { main: 'Paused', sub: null, why: null, dim: true }
  if (row.managed && !row.posting) return { main: 'Posting off', sub: null, why: null, dim: true }
  if (row.nextClip) return { main: row.nextClip, sub: null, why: null, dim: false }
  return { main: 'None', sub: null, why: null, dim: true }
}

/**
 * Determine the single state-appropriate main button (or null) and compact
 * "more" menu items for a managed account row (AU1 / AU11):
 * - At most two primary inline controls: the Posting switch and one main button.
 * - "Sign in again" inline ONLY for sign_in_again and wrong_account.
 * - "Resume" inline ONLY when paused.
 * - "Connect" inline ONLY when not_connected.
 * - Pause, Sign in again (when connected/paused/blocked), and Disconnect live in the "more" menu.
 */
export function rowControlsFor(
  row: AccountRowModel,
  handlers: {
    onTogglePause: () => void
    onSignIn: () => void
    onDisconnect: () => void
    onClearBlock?: () => void
    onUpdateUsername?: () => void
    onUseAnother?: () => void
    onMoveHere?: () => void
  }
): {
  primary: { label: string; main: boolean; onClick: () => void } | null
  menu: RowMenuItem[]
} {
  const needsSignIn = row.state === 'sign_in_again' || row.state === 'wrong_account'
  const isNotConnected = row.state === 'not_connected'
  const isPaused = !isNotConnected && !needsSignIn && (!row.active || row.state === 'paused')

  let primary: { label: string; main: boolean; onClick: () => void } | null = null
  const menu: RowMenuItem[] = []

  if (needsSignIn) {
    primary = { label: 'Sign in again', main: true, onClick: handlers.onSignIn }
    menu.push({
      id: row.active ? 'pause' : 'resume',
      label: row.active ? 'Pause' : 'Resume',
      onSelect: handlers.onTogglePause
    })
  } else if (isNotConnected) {
    primary = { label: 'Connect', main: true, onClick: handlers.onSignIn }
  } else if (isPaused) {
    primary = { label: 'Resume', main: false, onClick: handlers.onTogglePause }
    menu.push({ id: 'signin', label: 'Sign in again', onSelect: handlers.onSignIn })
  } else {
    // connected or blocked: keep inline row minimal; actions go in "more"
    if (row.state === 'blocked' && handlers.onClearBlock) {
      menu.push({ id: 'clear', label: 'I cleared this', onSelect: handlers.onClearBlock })
    }
    menu.push({ id: 'pause', label: 'Pause', onSelect: handlers.onTogglePause })
    menu.push({ id: 'signin', label: 'Sign in again', onSelect: handlers.onSignIn })
  }

  if (row.remoteConflict && handlers.onMoveHere) {
    menu.push({ id: 'move-here', label: 'Move account here', onSelect: handlers.onMoveHere })
  }
  if (handlers.onUpdateUsername) {
    menu.push({ id: 'update-username', label: 'Update username', onSelect: handlers.onUpdateUsername })
  }
  if (handlers.onUseAnother) {
    menu.push({ id: 'use-another', label: 'Use another account', onSelect: handlers.onUseAnother })
  }
  menu.push({ id: 'disconnect', label: 'Disconnect', danger: true, onSelect: handlers.onDisconnect })

  return { primary, menu }
}

export function AccountsSection({
  rows,
  top,
  now,
  showNext = true,
  unplannedNote = null,
  onOpenPost,
  onOpenConnect
}: {
  rows: AccountRowModel[]
  top: number
  now: number
  showNext?: boolean
  unplannedNote?: string | null
  onOpenPost: (post: Post) => void
  onOpenConnect: () => void
}) {
  const { accounts, busy, error, otherComputer, otherComputerBusy } = useBotApp()
  const [signInTarget, setSignInTarget] = useState<Account | null>(null)
  const [switchTarget, setSwitchTarget] = useState<Account | null>(null)
  const [disconnectTarget, setDisconnectTarget] = useState<Account | null>(null)
  const [guideOpen, setGuideOpen] = useState(false)
  const [otherOpen, setOtherOpen] = useState(false)
  const [otherSaveError, setOtherSaveError] = useState<string | null>(null)
  const [pendingPostOn, setPendingPostOn] = useState<Account[] | null>(null)
  const [refreshNotice, setRefreshNotice] = useState<{
    outcome: 'updated' | 'unchanged' | 'different_account' | 'sign_in_again' | 'blocked'
    detail: string
    offerSwitch: boolean
    account: Account
  } | null>(null)

  const handleUpdateUsername = async (acc: Account) => {
    setRefreshNotice(null)
    const res = await refreshAccountHandle(acc.id)
    if (!res.ok) return
    setRefreshNotice({
      outcome: res.outcome,
      detail: res.detail,
      offerSwitch: res.offer_switch,
      account: res.account ?? acc
    })
  }

  const handleSaveOtherComputer = async (input: {
    kind: 'git' | 'folder'
    name: string
    url?: string
    branch?: string
    path?: string
  }) => {
    setOtherSaveError(null)
    const res = await setOtherComputerSource(input)
    if (!res.ok) {
      setOtherSaveError(res.error)
      return
    }
    setOtherOpen(false)
  }

  const handleClearOtherComputer = async () => {
    setOtherSaveError(null)
    const ok = await clearOtherComputerSource()
    if (ok) setOtherOpen(false)
  }

  const togglePosting = (row: AccountRowModel) => {
    const acc = row.account
    if (!acc || !canPost(acc)) return
    const nextPosting = !row.posting
    if (nextPosting && needsFirstPostingConfirm(acc.id)) {
      const existingOn = accounts.filter((a) => a.id !== acc.id && isPostingOn(a))
      clearBotAppError()
      setPendingPostOn([...existingOn, acc])
      return
    }
    void setAccountFlags({ id: acc.id, active: acc.active, posting: nextPosting })
  }

  const confirmPostingOn = async (ticked: string[]) => {
    if (pendingPostOn && await applyPostingChoices(pendingPostOn, ticked)) setPendingPostOn(null)
  }

  const togglePause = (row: AccountRowModel) => {
    const acc = row.account
    if (!acc) return
    void setAccountFlags({ id: acc.id, active: !acc.active, posting: acc.posting })
  }

  const confirmDisconnect = async (purge: boolean) => {
    if (!disconnectTarget) return
    const id = disconnectTarget.id
    const ok = await removeAccount(id, purge)
    if (ok) setDisconnectTarget(null)
  }

  return (
    <section className="acc-section" aria-labelledby="dk-board">
      <div className="acc-section-head">
        <h2 id="dk-board">Accounts</h2>
        <div className="ux-bot-acts">
          {!otherComputer?.configured && (
            <Btn onClick={() => { setOtherSaveError(null); setOtherOpen(true) }}>
              Other computer
            </Btn>
          )}
          <Btn onClick={() => setGuideOpen(true)}>No account yet?</Btn>
          <Btn icon="settings" onClick={() => openSettings('limits')}>
            Limits
          </Btn>
          <Btn icon="plug" main onClick={onOpenConnect}>
            Connect account
          </Btn>
        </div>
      </div>

      {otherComputer?.configured && (
        <div className="acc-oc-bar" role="status">
          <div className="acc-oc-meta">
            <span className="acc-comp-tag">{otherComputer.computer ?? 'Other computer'}</span>
            {otherComputer.stale && otherComputer.age_minutes !== null && (
              <span className="acc-oc-age">Data from {fmtAgeMinutes(otherComputer.age_minutes)} ago</span>
            )}
            {otherComputer.offline && (
              <span className="acc-oc-offline" title={otherComputer.refresh_error ?? undefined}>
                Offline, showing saved copy
              </span>
            )}
          </div>
          <div className="acc-oc-bar-acts">
            <Btn disabled={otherComputerBusy} onClick={() => void refreshOtherComputer(true)}>
              {otherComputerBusy ? 'Refreshing...' : 'Refresh'}
            </Btn>
            <Btn onClick={() => { setOtherSaveError(null); setOtherOpen(true) }}>
              Source
            </Btn>
          </div>
        </div>
      )}

      {refreshNotice && (
        <div
          className={
            refreshNotice.outcome === 'different_account' || refreshNotice.outcome === 'blocked'
              ? 'acc-inline-err'
              : 'acc-inline-note'
          }
          role={refreshNotice.outcome === 'different_account' ? 'alert' : 'status'}
        >
          <span>{refreshNotice.detail}</span>
          <div className="acc-inline-acts">
            {refreshNotice.offerSwitch && (
              <Btn
                main
                onClick={() => {
                  const target = refreshNotice.account
                  setRefreshNotice(null)
                  setSwitchTarget(target)
                }}
              >
                Use another account
              </Btn>
            )}
            {refreshNotice.outcome === 'sign_in_again' && (
              <Btn
                main
                onClick={() => {
                  const target = refreshNotice.account
                  setRefreshNotice(null)
                  setSignInTarget(target)
                }}
              >
                Sign in again
              </Btn>
            )}
            <Btn onClick={() => setRefreshNotice(null)}>Dismiss</Btn>
          </div>
        </div>
      )}

      {error && !pendingPostOn && (
        <div className="acc-inline-err" role="alert">
          <span>{error}</span>
          <Btn onClick={clearBotAppError}>Dismiss</Btn>
        </div>
      )}

      {rows.length === 0 ? (
        <p className="acc-empty-inline">No accounts connected yet.</p>
      ) : (
        <div className={showNext ? 'acc-table' : 'acc-table acc-unplanned'} role="region" aria-label="Accounts">
          <div className="acc-head" aria-hidden="true">
            <span>Account</span>
            <span>State</span>
            <span>Views</span>
            <span>Today</span>
            {showNext && <span>Next post</span>}
            <span>Posting</span>
            <span className="acc-head-ctrl">Actions</span>
          </div>

          {rows.map((row) => {
            const tone = stateTone({ state: row.state, active: row.active })
            const label = stateLabel({ state: row.state, active: row.active })
            const next = nextPostText(row, now)
            const posts = row.lane ? newest(row.lane.posts, PER_LANE) : []
            const rowBusy = busy === `set:${row.id}` || busy === `remove:${row.id}` || busy === `connect:${row.id}` || busy === `refresh-handle:${row.id}` || busy === `move:${row.id}`
            const viewsPartial = row.lane ? partWords(row.lane.views) : null
            const viewsMissing = row.postsToday === 0 && !row.lane?.posts.length ? 'No data yet' : 'Unknown'
            const todayText =
              row.postsToday === null
                ? 'Unknown'
                : row.dailyCap !== null
                  ? `${fmtCount(row.postsToday)} / ${fmtCount(row.dailyCap)}`
                  : fmtCount(row.postsToday)

            const controls =
              row.managed && row.account
                ? rowControlsFor(row, {
                    onTogglePause: () => togglePause(row),
                    onSignIn: () => setSignInTarget(row.account),
                    onDisconnect: () => setDisconnectTarget(row.account),
                    onClearBlock: () => void resumeAccount(row.id),
                    onUpdateUsername: () => void handleUpdateUsername(row.account!),
                    onUseAnother: () => setSwitchTarget(row.account),
                    onMoveHere: row.remoteConflict ? () => void moveAccountHere(row.id) : undefined
                  })
                : null

            return (
              <article className="acc-row" key={row.id} data-account-id={row.id}>
                <div className="acc-row-main">
                  <div className="acc-cell acc-cell-id">
                    <PlatformMark platform={row.platform} />
                    <div className="acc-id-text">
                      <span className="acc-handle">{row.displayName}</span>
                      <small className="acc-plat-name">
                        {platformLabel(row.platform)} <BetaTag platform={row.platform} />
                        {row.remoteComputer && <span className="acc-comp-tag">{row.remoteComputer}</span>}
                      </small>
                    </div>
                  </div>

                  <div className="acc-cell acc-cell-state">
                    <span className="acc-m-label">State</span>
                    <span className={`acc-badge acc-tone-${tone}`}>
                      <span className="acc-dot" aria-hidden="true" />
                      {label}
                    </span>
                    {row.warmupDay !== null && row.warmupDays !== null && row.warmupDay > 0 && row.warmupDay <= row.warmupDays && (
                      <small className="acc-why">
                        Warm up day {row.warmupDay} of {row.warmupDays}
                      </small>
                    )}
                    {row.stateWhy && (row.state === 'blocked' || row.state === 'wrong_account') && (
                      <small className="acc-why">{row.stateWhy}</small>
                    )}
                  </div>

                  <div className="acc-cell acc-cell-num">
                    <span className="acc-m-label">Views</span>
                    <span className={row.views === null ? 'acc-val dk-none' : 'acc-val'}>
                      {row.views === null ? viewsMissing : fmtCount(row.views)}
                    </span>
                    {viewsPartial && <small>{viewsPartial}</small>}
                  </div>

                  <div className="acc-cell acc-cell-num">
                    <span className="acc-m-label">Today</span>
                    <span className={row.postsToday === null ? 'acc-val dk-none' : 'acc-val'}>{todayText}</span>
                  </div>

                  {showNext && (
                    <div className="acc-cell acc-cell-next">
                      <span className="acc-m-label">{row.remoteComputer ? 'Last post' : 'Next post'}</span>
                      <span className={next.dim ? 'acc-val dk-none' : 'acc-val'}>{next.main}</span>
                      {next.sub && <small className="acc-next-sub">{next.sub}</small>}
                      {next.why && <small className="acc-next-sub">{next.why}</small>}
                    </div>
                  )}

                  <div className="acc-cell acc-cell-post">
                    <span className="acc-m-label">Posting</span>
                    {row.managed && row.account ? (
                      <>
                        <button
                          type="button"
                          role="switch"
                          aria-checked={row.posting}
                          aria-label={`Posting for ${row.displayName}`}
                          className={row.posting ? 'acc-switch on' : 'acc-switch'}
                          disabled={rowBusy || !canPost(row.account)}
                          onClick={() => togglePosting(row)}
                        >
                          <span className="acc-switch-track" aria-hidden="true">
                            <span className="acc-switch-thumb" />
                          </span>
                          <span className="acc-switch-state">{row.posting ? 'On' : 'Off'}</span>
                        </button>
                        {row.remoteConflict && (
                          <small className="acc-why">
                            Active on {row.remoteConflict.computer}
                          </small>
                        )}
                      </>
                    ) : row.remoteComputer ? (
                      <small className="acc-remote-tag">Posts from {row.remoteComputer}</small>
                    ) : (
                      <small className="acc-remote-tag">Remote bot</small>
                    )}
                  </div>

                  <div className="acc-cell acc-cell-ctrl">
                    {controls ? (
                      <>
                        {controls.primary ? (
                          <Btn
                            className="acc-primary-btn"
                            main={controls.primary.main}
                            disabled={rowBusy}
                            onClick={controls.primary.onClick}
                          >
                            {controls.primary.label}
                          </Btn>
                        ) : null}
                        <RowMoreMenu
                          accountLabel={row.displayName}
                          items={controls.menu}
                          disabled={rowBusy}
                        />
                      </>
                    ) : (
                      <span className="acc-ctrl-empty" aria-hidden="true" />
                    )}
                  </div>
                </div>

                {reachLabel(row.reach) && (
                  <details className="dk-account-reach">
                    <summary title={reachViews(row.reach) ?? undefined}><ReachMark reach={row.reach} /></summary>
                    <ReachDetails reach={row.reach} />
                  </details>
                )}

                {posts.length > 0 && (
                  <div className={posts.length === 1 ? "acc-posts acc-posts-single" : "acc-posts"} aria-label={`Latest posts for ${row.displayName}`}>
                    {posts.map((post) => (
                      <PostTile key={post.id} post={post} top={top} now={now} onOpen={onOpenPost} />
                    ))}
                  </div>
                )}
              </article>
            )
          })}
        </div>
      )}
      {unplannedNote && <p className="dk-hint">{unplannedNote}</p>}

      {guideOpen && (
        <AccountGuideDialog
          onClose={() => setGuideOpen(false)}
          onConnectPlatform={() => {
            setGuideOpen(false)
            onOpenConnect()
          }}
        />
      )}

      {signInTarget && (
        <ConnectDialog
          existing={signInTarget}
          onClose={() => setSignInTarget(null)}
        />
      )}

      {switchTarget && (
        <ConnectDialog
          switchFrom={switchTarget}
          onClose={() => setSwitchTarget(null)}
        />
      )}

      {otherOpen && (
        <OtherComputerDialog
          current={otherComputer?.source ?? null}
          busy={otherComputerBusy}
          error={otherSaveError}
          onSave={handleSaveOtherComputer}
          onClear={handleClearOtherComputer}
          onClose={() => setOtherOpen(false)}
        />
      )}

      {disconnectTarget && (
        <DisconnectDialog
          account={disconnectTarget}
          busy={busy === `remove:${disconnectTarget.id}`}
          onConfirm={(purge) => void confirmDisconnect(purge)}
          onClose={() => setDisconnectTarget(null)}
        />
      )}

      {pendingPostOn && (
        <PostingConfirmDialog
          accounts={pendingPostOn}
          error={error}
          busy={Boolean(busy?.startsWith('set:'))}
          onConfirm={(ids) => void confirmPostingOn(ids)}
          onClose={() => setPendingPostOn(null)}
        />
      )}
    </section>
  )
}
