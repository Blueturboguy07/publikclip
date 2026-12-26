import { useMemo, useState } from 'react'
import { ageMinutes, fmtAge, fmtCount, fmtGuess, fmtUsd, newest, partWords, plural, toDesk } from '../desk/model'
import type { Desk, Need, Post } from '../desk/model'
import Timeline from '../desk/Timeline'
import { Btn, PostSheet } from '../desk/ui'
import { HomeShell } from '../accounts/BotControl'
import type { Go } from '../desk/ui'
import type { DeskFeed } from '../desk/useDesk'
import { AccountsSection } from '../accounts/AccountsSection'
import { buildAccountRows } from '../accounts/bridge'
import { ConnectDialog } from '../accounts/ConnectDialog'
import { EmptyState } from '../accounts/EmptyState'
import { refreshBotApp, useBotApp } from '../accounts/useBotApp'

/**
 * Home: big figures from the bot (preserving OP1..OP26 and OS4..OS8) plus the
 * accounts management table.
 */

interface Props {
  feed: DeskFeed
  go: Go
  canEdit: (post: Pick<Post, 'job'> & { editable?: boolean | null }) => boolean
  onEdit: (post: Pick<Post, 'job'> & { clipId?: string | null }) => void
}

/** posts per account on the board */
const PER_LANE = 3

function Stop({ need, quiet = false }: { need: Need; quiet?: boolean }) {
  return (
    <li>
      <strong>{need.title}</strong>
      {!quiet && <span>{need.act ? `${need.act}.` : 'Nothing for you to do.'}</span>}
      {need.next && <span>{need.next}</span>}
      {need.raw && (
        <details>
          <summary>Technical details</summary>
          <code>{need.raw}</code>
        </details>
      )}
    </li>
  )
}

/** OP3: what stands behind the estimate, or why there is none */
function estimateWords(m: Desk['money']): string {
  if (m.estimateWaiting === null) return 'The bot sent no list of its posts'
  if (m.estimateWaiting === 0) return 'No posts waiting'
  if (m.estimate === null) return 'Views or pay rules are missing'
  return [
    `${fmtCount(m.estimatePosts)} ${m.estimatePosts === 1 ? 'post has' : 'posts have'} enough views to be paid`,
    m.estimateLeftOut ? `${fmtCount(m.estimateLeftOut)} unknown` : null,
    m.estimateNoMin ? `minimum unknown for ${fmtCount(m.estimateNoMin)}` : null
  ]
    .filter(Boolean)
    .join(', ')
}

export default function Home({ feed, go, canEdit, onEdit }: Props) {
  const { status: remoteStatus, desk: remoteDesk, problem, errorCode, phase, reading, now, read } = feed
  const botApp = useBotApp()
  const [open, setOpen] = useState<Post | null>(null)
  const [connectOpen, setConnectOpen] = useState(false)

  const localDesk = useMemo<Desk | null>(
    () => (botApp.desk ? toDesk(botApp.desk, now) : null),
    [botApp.desk, now]
  )
  const desk = remoteDesk ?? localDesk
  const status = remoteDesk ? remoteStatus : botApp.desk

  const rows = useMemo(
    () => buildAccountRows(botApp.accounts, desk?.lanes ?? [], status),
    [botApp.accounts, desk, status]
  )

  // one scale for every view bar on the board, so that they can be compared (OP14)
  const top = Math.max(0, ...(desk?.lanes ?? []).flatMap((l) => newest(l.posts, PER_LANE).map((p) => p.views ?? 0)))
  const act = desk?.needs.filter((n) => n.act) ?? []
  const know = desk?.needs.filter((n) => !n.act) ?? []

  const isNoAccounts = errorCode === 'no_accounts'
  const isWaiting = !desk && (reading || (isNoAccounts && botApp.phase === 'loading'))
  const isNewUserEmpty =
    !desk && !reading && isNoAccounts && botApp.phase === 'ready' && botApp.bot.installed && rows.length === 0
  const isAccountsOnly = !desk && !reading && isNoAccounts && rows.length > 0
  const isFailed = !desk && !isWaiting && !isNewUserEmpty && !isAccountsOnly
  const hasPosts = Boolean(
    desk && (
      (status?.posts?.length ?? 0) > 0 ||
      (status?.recent_posts?.length ?? 0) > 0 ||
      (status?.posts_omitted ?? 0) > 0 ||
      (status?.earnings?.posts ?? 0) > 0 ||
      desk.lanes.some((l) => l.posts.length > 0)
    )
  )
  const hasMoneyOrViews = Boolean(
    desk && (
      (desk.money.approved ?? 0) > 0 ||
      (desk.money.paid ?? 0) > 0 ||
      (desk.money.pending ?? 0) > 0 ||
      (desk.money.estimate ?? 0) > 0 ||
      (desk.views.total ?? 0) > 0
    )
  )
  const postsConfirmedEmpty = Boolean(
    desk && (
      (Array.isArray(status?.posts) && status.posts.length === 0) ||
      (feed.source === 'local' && !status?.posts?.length)
    )
  )
  const isNoPostsYet = Boolean(desk && !hasPosts && !hasMoneyOrViews && postsConfirmedEmpty)
  const showNeedsPanel = Boolean(
    desk && (
      !isNoPostsYet ||
      feed.source !== 'local' ||
      act.length > 0 ||
      know.length > 0 ||
      desk.problems.length > 0 ||
      desk.resting.length > 0 ||
      !desk.needsKnown
    )
  )
  const showNext = !desk || desk.planned || rows.some((r) => r.nextSlotAt !== null) || desk.lanes.length === 0
  const unplannedNote =
    desk && !showNext
      ? `Next posts are unknown: the bot ${status?.post_plan?.length ? 'sent no time and no clip' : 'does not send its plan yet'}.`
      : null

  const retryAll = () => {
    read()
    void refreshBotApp()
  }

  return (
    <HomeShell go={go} feed={feed}>
      {isFailed && (
        <main className="dk-void" role="alert">
          <h1>The bot cannot be read</h1>
          <p>{problem ?? botApp.error ?? 'Could not read the bot status.'}</p>
          <div>
            <Btn icon="refresh" main onClick={retryAll}>
              Try again
            </Btn>
            <Btn icon="cut" onClick={() => go('studio')}>
              Go to Studio
            </Btn>
          </div>
        </main>
      )}

      {isWaiting && (
        <main className="dk-main" aria-busy="true" aria-label="Reading the bot">
          <div className="dk-ghost dk-ghost-top" />
          {[0, 1, 2, 3, 4, 5].map((i) => (
            <div className="dk-ghost" key={i} />
          ))}
        </main>
      )}

      {isNewUserEmpty && (
        <main className="dk-main">
          <EmptyState
            line="Connect a YouTube, Instagram, or TikTok account to start."
            action="Connect account"
            icon="plug"
            onAction={() => setConnectOpen(true)}
          />
        </main>
      )}

      {isAccountsOnly && (
        <main className="dk-main">
          <p className="dk-noposts">No posts yet. Start the bot or clip a video in Studio to publish your first post.</p>
          <AccountsSection
            rows={rows}
            top={top}
            now={now}
            onOpenPost={setOpen}
            onOpenConnect={() => setConnectOpen(true)}
          />
        </main>
      )}

      {desk && (
        <main className="dk-main">
          <section className={showNeedsPanel ? 'dk-top' : 'dk-top dk-top-single'}>
            {isNoPostsYet ? (
              <div className="dk-money dk-money-empty">
                <p className="dk-noposts">
                  No posts yet. Start the bot or clip a video in Studio to publish your first post.
                </p>
              </div>
            ) : (
            <div className="dk-money" aria-label="Money">
              <dl className={partWords(desk.money.approvedOf) || partWords(desk.money.pendingOf) ? 'dk-part' : undefined}>
                <div className="dk-lead">
                  <dt>Approved</dt>
                  <dd className={desk.money.approved === null ? 'dk-none' : ''}>{fmtUsd(desk.money.approved)}</dd>
                  {partWords(desk.money.approvedOf) && <dd className="dk-foot">{partWords(desk.money.approvedOf)}</dd>}
                </div>
                <div className="dk-lead">
                  <dt>Paid out</dt>
                  <dd className={desk.money.paid === null ? 'dk-none' : ''}>{fmtUsd(desk.money.paid)}</dd>
                </div>
                <div>
                  <dt>Pending</dt>
                  <dd className={desk.money.pending === null ? 'dk-none' : ''}>{fmtUsd(desk.money.pending)}</dd>
                  {partWords(desk.money.pendingOf) && <dd className="dk-foot">{partWords(desk.money.pendingOf)}</dd>}
                </div>
                <div className="dk-guess">
                  <dt>Our estimate</dt>
                  <dd className={desk.money.estimate === null ? 'dk-none' : ''}>
                    {fmtGuess(desk.money.estimate)}
                  </dd>
                  <dd className="dk-foot">
                    {estimateWords(desk.money)}
                  </dd>
                </div>
              </dl>
              <p className="dk-views">
                <strong>{fmtCount(desk.views.total)}</strong> {desk.views.total === 1 ? 'view' : 'views'}
                {desk.views.read !== null && desk.views.posts !== null && ` on ${fmtCount(desk.views.read)} of ${plural(desk.views.posts, 'post')}`}
                {desk.views.withWarmups !== null && desk.views.withWarmups !== desk.views.total && (
                  <span>{fmtCount(desk.views.withWarmups)} with warm-ups</span>
                )}
                <span className={desk.views.old ? 'dk-old' : ''}>
                  {ageMinutes(desk.views.at, now) === null ? 'Read at an unknown time' : `Read ${fmtAge(desk.views.at, now)}`}
                </span>
                {desk.money.at && <span>Marketplaces read {fmtAge(desk.money.at, now)}</span>}
              </p>
            </div>

            )}

            {showNeedsPanel && (
            <div className="dk-needs">
              <h2>Needs you</h2>
              {act.length === 0 && (phase === 'first' || desk.needsKnown) && (
                <p className="dk-clear">{phase === 'first' ? 'Reading' : 'Nothing right now'}</p>
              )}
              {act.length > 0 && (
                <ul>
                  {act.map((n) => (
                    <Stop key={n.id} need={n} />
                  ))}
                </ul>
              )}
              {phase !== 'first' && !desk.needsKnown && (
                <p className={act.length > 0 ? 'dk-resting' : 'dk-clear'}>Unknown whether an account is stopped</p>
              )}
              {know.length > 0 && (
                <ul className="dk-know">
                  {know.map((n) => (
                    <Stop key={n.id} need={n} />
                  ))}
                </ul>
              )}
              {desk.problems.length > 0 && (
                <details className="dk-faults">
                  <summary>Bot problems, {fmtCount(desk.problems.length)}</summary>
                  <p>Nothing for you to do.</p>
                  <ul>
                    {desk.problems.map((n) => (
                      <Stop key={n.id} need={n} quiet />
                    ))}
                  </ul>
                </details>
              )}
              {desk.resting.map((line) => (
                <p className="dk-resting" key={line}>{line}</p>
              ))}
            </div>
            )}

            <Timeline plain rows={desk.lanes.flatMap((l) => l.posts)} now={now} onOpen={setOpen} />
          </section>

          <AccountsSection
            rows={rows}
            top={top}
            now={now}
            showNext={showNext}
            unplannedNote={unplannedNote}
            onOpenPost={setOpen}
            onOpenConnect={() => setConnectOpen(true)}
          />
        </main>
      )}

      {connectOpen && <ConnectDialog onClose={() => setConnectOpen(false)} />}

      {open && (
        <PostSheet
          key={open.id}
          post={open}
          now={now}
          accountLabel={desk?.lanes.find((l) => l.account === open.account)?.name ?? open.account}
          go={go}
          onEdit={canEdit(open) ? () => onEdit(open) : null}
          onClose={() => setOpen(null)}
        />
      )}
    </HomeShell>
  )
}
