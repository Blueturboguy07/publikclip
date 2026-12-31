import { useCallback, useEffect, useMemo, useState } from 'react'
import type React from 'react'
import { ageMinutes, fmtAge, fmtCount, fmtGuess, fmtSlot, fmtUsd, newest, partWords, plural, toDesk } from '../desk/model'
import type { Desk, Need, Post } from '../desk/model'
import Timeline from '../desk/Timeline'
import { Btn, Icon, platformIcon, PAYOUTS_VIEW, PostSheet, VIEWS_VIEW } from '../desk/ui'
import { HomeShell, useBotStart } from '../accounts/BotControl'
import type { Go } from '../desk/ui'
import type { DeskFeed } from '../desk/useDesk'
import { AccountsSection } from '../accounts/AccountsSection'
import { getBotBridge } from '../accounts/bridge'
import { summarizeUnlinkedMarketplaces } from '../desk/marketplaceLinks'
import type { Market } from '../desk/useMarket'
import type { BotMarketplaceSetting } from '../types'
import { BusinessContextPanel } from '../accounts/BusinessContextPanel'
import type { ConnectedAccountLike } from '../accounts/businessContext'
import { buildAccountRows } from '../accounts/bridge'
import type { Account } from '../accounts/bridge'
import { ConnectDialog, ConnectPanel } from '../accounts/ConnectDialog'
import { refreshBotApp, resumeAccount, resumeBot, useBotApp } from '../accounts/useBotApp'
import { READY_VIEW, useReviewList } from './ReadyForYou'
import { buildVisiblePayouts, totalClaimableUsd } from '../desk/payouts'
import './payouts.css'
import { useAppeals } from '../accounts/useAppeals'
import { openChatSetup } from './settingsStore'
import { appealNeedsSentence, findAppealForPost, isWaitingForOwner } from '../desk/appeals'

/**
 * Home: big figures from the bot (preserving OP1..OP26 and OS4..OS8) plus the
 * accounts management table.
 */

interface Props {
  feed: DeskFeed
  go: Go
  market?: Market
  onOpenPlatforms?: () => void
  canEdit: (post: Pick<Post, 'job'> & { editable?: boolean | null }) => boolean
  onEdit: (post: Pick<Post, 'job'> & { clipId?: string | null }) => void
}

/** posts per account on the board */
const PER_LANE = 3

function cleanLocalNeedText(text: string | null, isLocal: boolean): string | null {
  if (!text) return null
  if (!isLocal) return text
  return text.replace(/ on the PC\b/gi, ' here')
}

function Stop({
  need,
  quiet = false,
  isLocal = false,
  action
}: {
  need: Need
  quiet?: boolean
  isLocal?: boolean
  action?: React.ReactNode
}) {
  const actText = cleanLocalNeedText(need.act, isLocal)
  return (
    <li>
      <div className="ux-need-row">
        <div className="ux-need-copy">
          <strong>{need.title}</strong>
          {!quiet && <span>{actText ? `${actText}.` : 'Nothing for you to do.'}</span>}
          {need.next && <span>{need.next}</span>}
        </div>
        {action && <div className="ux-need-acts">{action}</div>}
      </div>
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

export default function Home({ feed, go, market, onOpenPlatforms, canEdit, onEdit }: Props) {
  const readyCount = useReviewList().data?.count ?? 0
  const { status: remoteStatus, desk: remoteDesk, problem, errorCode, phase, reading, now, read } = feed
  const botApp = useBotApp()
  const botStart = useBotStart()
  const appeals = useAppeals(feed)
  const appealItems = appeals.data?.items ?? []
  const waitingAppeals = useMemo(() => appealItems.filter(isWaitingForOwner), [appealItems])
  const [open, setOpen] = useState<Post | null>(null)
  const [connectOpen, setConnectOpen] = useState(false)
  const [connectExisting, setConnectExisting] = useState<Account | null>(null)
  const [marketplaces, setMarketplaces] = useState<BotMarketplaceSetting[]>([])

  const loadMarketplaces = useCallback(async () => {
    const bridge = getBotBridge()
    if (!bridge.marketplacesGet) return
    try {
      const res = await bridge.marketplacesGet()
      if (res.ok && Array.isArray(res.marketplaces)) {
        setMarketplaces(res.marketplaces)
      }
    } catch {
      // Keep last known marketplaces state on transient bridge error.
    }
  }, [])

  useEffect(() => {
    void loadMarketplaces()
  }, [loadMarketplaces, now, market?.linkChecks, market?.scans])

  useEffect(() => {
    if (market && !market.availability && market.connections.length === 0) {
      void market.load('campaigns', 'earnings')
    }
  }, [market])

  const unlinkedSummary = useMemo(
    () =>
      summarizeUnlinkedMarketplaces(
        marketplaces,
        market?.connections,
        new Set(botApp.accounts.filter((a) => a.posting === false).map((a) => a.id))
      ),
    [marketplaces, market?.connections, botApp.accounts]
  )

  const localDesk = useMemo<Desk | null>(
    () => (botApp.desk ? toDesk(botApp.desk, now) : null),
    [botApp.desk, now]
  )
  const desk = remoteDesk ?? localDesk
  const status = remoteDesk ? remoteStatus : botApp.desk
  const payoutRows = useMemo(
    () => buildVisiblePayouts(market?.earnings, market?.connections, desk?.payouts?.sites),
    [market?.earnings, market?.connections, desk?.payouts?.sites]
  )
  const claimableRows = useMemo(() => payoutRows.filter((r) => r.can_claim), [payoutRows])
  const claimableTotal = useMemo(
    () => totalClaimableUsd(payoutRows) ?? desk?.payouts?.claimable ?? null,
    [payoutRows, desk?.payouts?.claimable]
  )
  useEffect(() => {
    if (market && market.payoutChecks > 0) read()
  }, [market?.payoutChecks, read])

  const rows = useMemo(
    () => buildAccountRows(botApp.accounts, desk?.lanes ?? [], status, botApp.otherComputer),
    [botApp.accounts, desk, status, botApp.otherComputer]
  )

  const extraConnected = useMemo<ConnectedAccountLike[]>(() => {
    const out: ConnectedAccountLike[] = []
    for (const a of status?.accounts ?? []) {
      const plat = (a.platform ?? '').toLowerCase()
      if (plat !== 'instagram' && plat !== 'tiktok' && plat !== 'youtube') continue
      const handle = (a.url || a.handle || '').trim()
      if (!handle) continue
      out.push({ platform: plat, handle, state: 'connected' })
    }
    return out
  }, [status])

  // one scale for every view bar on the board, so that they can be compared (OP14)
  const top = Math.max(0, ...(desk?.lanes ?? []).flatMap((l) => newest(l.posts, PER_LANE).map((p) => p.views ?? 0)))
  const act = desk?.needs.filter((n) => n.act) ?? []
  const know = desk?.needs.filter((n) => !n.act) ?? []

  const isNoAccounts = errorCode === 'no_accounts'
  // stays true while the desk is read again: a reread must not close a dialog that is open on this layout
  const isAccountsOnly = !desk && isNoAccounts && rows.length > 0
  const isWaiting = !desk && !isAccountsOnly && (reading || (isNoAccounts && botApp.phase === 'loading'))
  const isNewUserEmpty =
    !desk && !reading && isNoAccounts && botApp.phase === 'ready' && botApp.bot.installed && rows.length === 0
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
      (claimableTotal ?? 0) > 0 ||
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
      claimableRows.length > 0 ||
      readyCount > 0 ||
      act.length > 0 ||
      waitingAppeals.length > 0 ||
      unlinkedSummary !== null ||
      know.length > 0 ||
      desk.problems.length > 0 ||
      desk.resting.length > 0 ||
      !desk.needsKnown
    )
  )
  // nothing to do and nothing to tell: one line, not a panel
  const needsIdle = Boolean(
    desk?.needsKnown && claimableRows.length === 0 && readyCount === 0 && act.length === 0 && know.length === 0 &&
    waitingAppeals.length === 0 && !unlinkedSummary && desk.problems.length === 0 && desk.resting.length === 0
  )
  // the one post that goes out next, over all accounts
  const upNext = rows
    .filter((r) => r.nextSlotAt && Date.parse(r.nextSlotAt) >= now)
    .sort((a, b) => Date.parse(a.nextSlotAt!) - Date.parse(b.nextSlotAt!))[0] ?? null
  const showNext = !desk || desk.planned || rows.some((r) => r.nextSlotAt !== null) || desk.lanes.length === 0
  const unplannedNote = desk && !showNext ? 'Next posts are unknown (no schedule yet).' : null

  const retryAll = () => {
    read()
    void refreshBotApp()
    void appeals.refresh()
  }

  const isLocalDesk = feed.source === 'local' || !remoteDesk
  const findLocalAccount = (who: string): Account | null => {
    const key = who.trim().toLowerCase().replace(/^@/, '')
    return (
      botApp.accounts.find(
        (a) => a.id.toLowerCase() === key || a.handle.toLowerCase().replace(/^@/, '') === key
      ) ?? null
    )
  }

  const renderNeedAction = (n: Need) => {
    if (n.id === 'unread') {
      return (
        <Btn icon="refresh" onClick={retryAll}>
          Retry read
        </Btn>
      )
    }
    if (n.id === 'paused' && isLocalDesk) {
      return (
        <Btn icon="check" main disabled={botApp.busy === 'bot'} onClick={() => void resumeBot()}>
          Resume
        </Btn>
      )
    }
    if (n.id === 'loop' && isLocalDesk && botApp.bot.installed) {
      return (
        <Btn icon="check" main disabled={botApp.busy === 'bot'} onClick={() => botStart.start()}>
          Start bot
        </Btn>
      )
    }
    if (n.id.startsWith('block:') || n.id.startsWith('account:')) {
      const parts = n.id.split(':')
      const who = parts[1] ?? ''
      const kind = parts[2] ?? ''
      const matched = findLocalAccount(who)
      if (kind === 'login_required') {
        return (
          <Btn
            icon="plug"
            main
            onClick={() => {
              setConnectExisting(matched)
              setConnectOpen(true)
            }}
          >
            Sign in again
          </Btn>
        )
      }
      if (kind === 'not_connected') {
        return (
          <Btn icon="target" onClick={() => go('campaigns')}>
            Open Platforms
          </Btn>
        )
      }
      const busyThis = botApp.busy === `resume:${who}`
      return (
        <>
          {(kind === 'captcha' || kind === 'challenge' || kind === 'security_check') && matched && (
            <Btn
              icon="plug"
              onClick={() => {
                setConnectExisting(matched)
                setConnectOpen(true)
              }}
            >
              Sign in again
            </Btn>
          )}
          <Btn icon="check" disabled={busyThis} onClick={() => void resumeAccount(who)}>
            {busyThis ? 'Clearing...' : 'I cleared this'}
          </Btn>
        </>
      )
    }
    return null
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
        <main className="dk-main dk-main-empty">
          <div className="bc-home-empty">
            <section className="acc-empty-state">
              <div className="ux-auto-hero" data-testid="home-auto-setup">
                <div className="ux-auto-hero-copy">
                  <strong>Automatic setup</strong>
                  <span>Connect accounts, pick platforms, and set limits in one guided chat.</span>
                </div>
                <div className="ux-auto-hero-acts">
                  <Btn icon="send" main onClick={() => openChatSetup()}>
                    Set up by chat
                  </Btn>
                </div>
              </div>
              <h1>Connect an account</h1>
              <ConnectPanel inline />
            </section>
            <BusinessContextPanel llm={botApp.llm ?? 'publik'} variant="home" accounts={extraConnected} />
          </div>
        </main>
      )}

      {/* One table for both layouts: a dialog opened in it stays open when the first posts arrive. */}
      {(isAccountsOnly || desk) && (
        <main className="dk-main">
          {/* CH1: set-up by chat stays reachable once there is something on Home */}
          <div className="ux-home-chat-bar">
            <span>Want the app to guide your accounts, limits, and platforms?</span>
            <Btn icon="send" onClick={() => openChatSetup()}>
              Set up by chat
            </Btn>
          </div>

          {desk ? (
              <section className={upNext ? 'dk-top' : 'dk-top dk-top-single'}>
                {isNoPostsYet ? (
                  <div className="dk-money dk-money-empty">
              <p className="dk-noposts">
                No posts yet.
                <span className="ux-empty-links">
                  {botApp.bot.installed && botApp.accounts.length > 0 && !botApp.bot.running && (
                    <button type="button" className="ux-link-btn" onClick={() => botStart.start()}>
                      Start bot
                    </button>
                  )}

                </span>
              </p>
                  </div>
                ) : (
                <div className="dk-money" aria-label="Money">
                  <button
                    type="button"
                    className="ux-money-btn dk-money-btn"
                    onClick={() => go('clips', PAYOUTS_VIEW)}
                    aria-label="Open Payouts"
                  >
                  <dl className={partWords(desk.money.approvedOf) || partWords(desk.money.pendingOf) ? 'dk-part' : undefined}>
                    {claimableTotal !== null && claimableTotal > 0 && (
                      <div className="dk-lead dk-claimable">
                        <dt>Ready to claim</dt>
                        <dd data-testid="home-claimable-amount">{fmtUsd(claimableTotal)}</dd>
                      </div>
                    )}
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
                  <span className="ux-money-cue">
                    {claimableTotal !== null && claimableTotal > 0 ? 'Claim payouts' : 'View payouts'}
                  </span>
                  </button>
                  <button
                    type="button"
                    className="dk-views-link"
                    onClick={() => go('clips', VIEWS_VIEW)}
                  >
                    <strong>{fmtCount(desk.views.total)}</strong> {desk.views.total === 1 ? 'view' : 'views'}
                    {desk.views.read !== null && desk.views.posts !== null && ` on ${fmtCount(desk.views.read)} of ${plural(desk.views.posts, 'post')}`}
                    {desk.views.withWarmups !== null && desk.views.withWarmups !== desk.views.total && (
                      <span>{fmtCount(desk.views.withWarmups)} with warm-ups</span>
                    )}
                    <span className={desk.views.old ? 'dk-old' : ''}>
                      {ageMinutes(desk.views.at, now) === null ? 'Read at an unknown time' : `Read ${fmtAge(desk.views.at, now)}`}
                    </span>
                    {desk.money.at && <span>Marketplaces read {fmtAge(desk.money.at, now)}</span>}
                  </button>
                </div>

                )}

                {upNext && (
                  <div className="dk-upnext">
                    <p className="dk-upnext-label"><Icon name="clips" />Next post</p>
                    <p className="dk-upnext-time">{fmtSlot(upNext.nextSlotAt!, now)}</p>
                    {upNext.nextClip && <p className="dk-upnext-clip" title={upNext.nextClip}>{upNext.nextClip}</p>}
                    <p className="dk-upnext-account" title={upNext.displayName}><Icon name={platformIcon(upNext.platform)} />{`To ${upNext.displayName}`}</p>
                  </div>
                )}

                {showNeedsPanel && (
                <div className={needsIdle ? 'dk-needs dk-needs-idle' : 'dk-needs'}>
                  <h2>Needs you</h2>
                  {claimableRows.length === 0 && readyCount === 0 && act.length === 0 && waitingAppeals.length === 0 && !unlinkedSummary && (phase === 'first' || desk.needsKnown) && (
                    <p className="dk-clear">{phase === 'first' ? 'Reading' : 'Nothing right now'}</p>
                  )}
                  {(claimableRows.length > 0 || readyCount > 0 || act.length > 0 || waitingAppeals.length > 0 || unlinkedSummary !== null) && (
                    <ul>
                      {claimableRows.map((row, idx) => {
                        const opening = market?.claiming === row.marketplace
                        return (
                          <li key={`claim:${row.marketplace}`} data-testid={`home-claim-need-${row.marketplace}`}>
                            <div className="ux-need-row">
                              <div className="ux-need-copy">
                                <strong>{row.label} payout</strong>
                                {claimableRows.length > 1 && <span>{fmtUsd(row.ready_to_claim_usd)}</span>}
                              </div>
                              <div className="ux-need-acts">
                                <Btn
                                  icon="open"
                                  main={idx === 0}
                                  disabled={opening}
                                  data-testid={`home-claim-${row.marketplace}`}
                                  onClick={() => {
                                    if (market) void market.openPayouts(row.marketplace)
                                    else go('clips', PAYOUTS_VIEW)
                                  }}
                                >
                                  {opening ? 'Opening...' : 'Claim'}
                                </Btn>
                              </div>
                            </div>
                          </li>
                        )
                      })}
                      {readyCount > 0 && (
                        <li data-testid="home-ready-need">
                          <div className="ux-need-row">
                            <div className="ux-need-copy">
                              <strong>{plural(readyCount, 'clip')} ready for you</strong>
                            </div>
                            <div className="ux-need-acts">
                              <Btn
                                icon="clips"
                                main={claimableRows.length === 0}
                                onClick={() => go('clips', READY_VIEW)}
                              >
                                Ready for you
                              </Btn>
                            </div>
                          </div>
                        </li>
                      )}
                      {unlinkedSummary && (
                        <li data-testid="home-unlinked-need">
                          <div className="ux-need-row">
                            <div className="ux-need-copy">
                              <strong>{unlinkedSummary.title}</strong>
                              <span>{unlinkedSummary.why}</span>
                            </div>
                            <div className="ux-need-acts">
                              <Btn
                                icon="plug"
                                main={claimableRows.length === 0 && readyCount === 0}
                                onClick={() => {
                                  if (onOpenPlatforms) onOpenPlatforms()
                                  else go('campaigns')
                                }}
                              >
                                Link
                              </Btn>
                            </div>
                          </div>
                        </li>
                      )}
                      {waitingAppeals.map((ap) => (
                        <li key={`appeal:${ap.submission_id}`} className="dk-needs-appeal">
                          <div className="ux-need-row">
                            <button
                              type="button"
                              className="dk-needs-appeal-btn ux-need-copy"
                              onClick={() => go('appeals', ap.submission_id)}
                            >
                              <strong>Appeal waits for you</strong>
                              <span>{appealNeedsSentence(ap)}</span>
                            </button>
                            <div className="ux-need-acts">
                              <Btn icon="appeal" onClick={() => go('appeals', ap.submission_id)}>
                                See appeal
                              </Btn>
                            </div>
                          </div>
                        </li>
                      ))}
                      {act.map((n) => (
                        <Stop key={n.id} need={n} isLocal={isLocalDesk} action={renderNeedAction(n)} />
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

                <div className="dk-top-activity">
                  <Timeline plain rows={desk.lanes.flatMap((l) => l.posts)} now={now} onOpen={setOpen} />

                </div>
              </section>
          ) : (
              <p className="dk-noposts">
                No posts yet.
                <span className="ux-empty-links">
                  {botApp.bot.installed && botApp.accounts.length > 0 && !botApp.bot.running && (
                    <button type="button" className="ux-link-btn" onClick={() => botStart.start()}>
                      Start bot
                    </button>
                  )}

                </span>
              </p>
          )}

          <AccountsSection
            rows={rows}
            top={top}
            now={now}
            showNext={desk ? showNext : true}
            unplannedNote={desk ? unplannedNote : null}
            onOpenPost={setOpen}
            onOpenConnect={() => setConnectOpen(true)}
          />
          <BusinessContextPanel llm={botApp.llm ?? 'publik'} variant="home" accounts={extraConnected} />

        </main>
      )}

      {connectOpen && (
        <ConnectDialog
          existing={connectExisting}
          onClose={() => {
            setConnectOpen(false)
            setConnectExisting(null)
          }}
        />
      )}

      {open && (
        <PostSheet
          key={open.id}
          post={open}
          now={now}
          accountLabel={desk?.lanes.find((l) => l.account === open.account)?.name ?? open.account}
          go={go}
          onEdit={canEdit(open) ? () => onEdit(open) : null}
          onAppeal={
            open.state === 'rejected' || findAppealForPost(open, appealItems)
              ? () => {
                  const matched = findAppealForPost(open, appealItems)
                  setOpen(null)
                  go('appeals', matched?.submission_id)
                }
              : null
          }
          onClose={() => setOpen(null)}
        />
      )}
      {botStart.dialog}
    </HomeShell>
  )
}
