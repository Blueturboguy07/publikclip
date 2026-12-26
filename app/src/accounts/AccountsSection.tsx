import { useState } from 'react'
import { fmtAge, fmtCount, fmtSlot, isShort, meter, newest, partWords, STATE_WORDS, whenOf } from '../desk/model'
import type { Post } from '../desk/model'
import { Meter, needWords, State, Thumb } from '../desk/ui'
import { AccBtn as Btn } from './AccBtn'
import { canPost, isPostingOn, stateLabel, stateTone } from './bridge'
import type { Account, AccountRowModel } from './bridge'
import { ConnectDialog } from './ConnectDialog'
import { DisconnectDialog } from './DisconnectDialog'
import { BetaTag, PlatformMark, platformLabel } from './PlatformMark'
import { PostingConfirmDialog } from './PostingConfirmDialog'
import { RowMoreMenu } from './RowMoreMenu'
import type { RowMenuItem } from './RowMoreMenu'
import {
  clearBotAppError,
  markPostingConfirmed,
  needsFirstPostingConfirm,
  removeAccount,
  setAccountFlags,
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
      {post.thumb && <Thumb src={post.thumb} platform={post.platform} />}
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

function nextPostText(row: AccountRowModel, now: number): { main: string; sub: string | null; why: string | null; dim: boolean } {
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
    // connected or blocked: no extra inline main button; Pause & Sign in again go in "more"
    menu.push({ id: 'pause', label: 'Pause', onSelect: handlers.onTogglePause })
    menu.push({ id: 'signin', label: 'Sign in again', onSelect: handlers.onSignIn })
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
  const { accounts, busy, error } = useBotApp()
  const [signInTarget, setSignInTarget] = useState<Account | null>(null)
  const [disconnectTarget, setDisconnectTarget] = useState<Account | null>(null)
  const [pendingPostOn, setPendingPostOn] = useState<{ account: Account; list: Account[] } | null>(null)

  const togglePosting = (row: AccountRowModel) => {
    const acc = row.account
    if (!acc || !canPost(acc)) return
    const nextPosting = !row.posting
    if (nextPosting && needsFirstPostingConfirm(acc.id)) {
      const existingOn = accounts.filter((a) => a.id !== acc.id && isPostingOn(a))
      setPendingPostOn({ account: acc, list: [...existingOn, acc] })
      return
    }
    void setAccountFlags({ id: acc.id, active: acc.active, posting: nextPosting })
  }

  const confirmPostingOn = async () => {
    if (!pendingPostOn) return
    const target = pendingPostOn.account
    markPostingConfirmed()
    setPendingPostOn(null)
    await setAccountFlags({ id: target.id, active: target.active, posting: true })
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
        <Btn icon="plug" main onClick={onOpenConnect}>
          Connect account
        </Btn>
      </div>

      {error && (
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
            const rowBusy = busy === `set:${row.id}` || busy === `remove:${row.id}` || busy === `connect:${row.id}`
            const viewsPartial = row.lane ? partWords(row.lane.views) : null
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
                    onDisconnect: () => setDisconnectTarget(row.account)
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
                      </small>
                    </div>
                  </div>

                  <div className="acc-cell acc-cell-state">
                    <span className="acc-m-label">State</span>
                    <span className={`acc-badge acc-tone-${tone}`}>
                      <span className="acc-dot" aria-hidden="true" />
                      {label}
                    </span>
                    {row.stateWhy && (row.state === 'blocked' || row.state === 'wrong_account') && (
                      <small className="acc-why">{row.stateWhy}</small>
                    )}
                  </div>

                  <div className="acc-cell acc-cell-num">
                    <span className="acc-m-label">Views</span>
                    <span className={row.views === null ? 'acc-val dk-none' : 'acc-val'}>
                      {row.views === null ? 'Unknown' : fmtCount(row.views)}
                    </span>
                    {viewsPartial && <small>{viewsPartial}</small>}
                  </div>

                  <div className="acc-cell acc-cell-num">
                    <span className="acc-m-label">Today</span>
                    <span className={row.postsToday === null ? 'acc-val dk-none' : 'acc-val'}>{todayText}</span>
                  </div>

                  {showNext && (
                    <div className="acc-cell acc-cell-next">
                      <span className="acc-m-label">Next post</span>
                      <span className={next.dim ? 'acc-val dk-none' : 'acc-val'}>{next.main}</span>
                      {next.sub && <small className="acc-next-sub">{next.sub}</small>}
                      {next.why && <small className="acc-next-sub">{next.why}</small>}
                    </div>
                  )}

                  <div className="acc-cell acc-cell-post">
                    <span className="acc-m-label">Posting</span>
                    {row.managed && row.account ? (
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
                        ) : (
                          <span className="acc-ctrl-empty" aria-hidden="true" />
                        )}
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

                {posts.length > 0 && (
                  <div className="acc-posts" aria-label={`Latest posts for ${row.displayName}`}>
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

      {signInTarget && (
        <ConnectDialog
          existing={signInTarget}
          onClose={() => setSignInTarget(null)}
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
          accounts={pendingPostOn.list}
          busy={busy === `set:${pendingPostOn.account.id}`}
          onConfirm={() => void confirmPostingOn()}
          onClose={() => setPendingPostOn(null)}
        />
      )}
    </section>
  )
}
