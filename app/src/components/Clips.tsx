import { useEffect, useMemo, useRef, useState } from 'react'
import { api, bot } from '../api'
import type { LoopOverview } from '../types'
import { channels, clipRows, FILTERS, isPosted, sortRows } from '../desk/clips'
import type { Channel, Filter, Order } from '../desk/clips'
import {
  clipDate,
  clipName,
  fmtAge,
  fmtCount,
  fmtRate,
  fmtUsd,
  plural,
  STATE_WORDS,
  whenOf
} from '../desk/model'
import type { Desk, Post } from '../desk/model'
import {
  Btn,
  Icon,
  platformIcon,
  platformName,
  PostSheet,
  Shell,
  State,
  Thumb,
  PAYOUTS_VIEW,
  VIEWS_VIEW
} from '../desk/ui'
import type { Go } from '../desk/ui'
import { ReachDetails, reachLabel, reachViews } from '../desk/reach'
import { openLink } from '../desk/source'
import type { DeskFeed } from '../desk/useDesk'
import type { Market } from '../desk/useMarket'
import Timeline from '../desk/Timeline'
import { clipJob, clipSet, isTauriRuntime, mediaUrl } from '../editor/bridge'
import { getEditRev, preparePostingRender } from '../editor/renderSync'
import type { BridgeClipJobResponse, ClipAction } from '../editor/types'
import '../editor/editor.css'
import { buildVisiblePayouts, fmtPayoutAmount, fmtPayoutFactsLine, fmtWaitingDetail, totalClaimableUsd } from '../desk/payouts'
import '../desk/ux-b.css'
import './payouts.css'
import ReadyForYou, { READY_VIEW } from './ReadyForYou'
import ScoreCheck from './ScoreCheck'
import ViewsTab from './ViewsTab'
import { adLabelBadge, ClipCaptionAndPostPanel } from './ClipCaptionAndPostPanel'
import { useAppeals } from '../accounts/useAppeals'
import { findAppealForPost } from '../desk/appeals'
import type { AppealItem } from '../desk/appeals'
import { RowMoreMenu } from '../accounts/RowMoreMenu'
import type { RowMenuItem } from '../accounts/RowMoreMenu'

/** Clips: Every post and stored clip opens into its details and actions. */

interface Props {
  feed: DeskFeed
  market: Market
  go: Go
  /** show only the clips of this campaign */
  campaign: string | null
  canEdit: (post: Pick<Post, 'job'> & { editable?: boolean | null }) => boolean
  onEdit: (post: Pick<Post, 'job'> & { clipId?: string | null }) => void
}

type View = 'clips' | 'ready' | 'views' | 'payouts' | 'score'
const VIEWS: [View, string, 'clips' | 'sparkles' | 'eye' | 'dollar' | 'chart'][] = [
  ['clips', 'All clips', 'clips'],
  ['ready', 'Ready for you', 'sparkles'],
  ['views', 'Views', 'eye'],
  ['payouts', 'Payouts', 'dollar'],
  ['score', 'Score check', 'chart']
]
const PAGE = 60

const CLIP_ACTIONS: { action: ClipAction; label: string; icon: 'check' | 'pause' | 'refresh' | 'play' }[] = [
  { action: 'approve', label: 'Approve', icon: 'check' },
  { action: 'hold', label: 'Hold', icon: 'pause' },
  { action: 'retry', label: 'Retry', icon: 'refresh' },
  { action: 'post_next', label: 'Post next', icon: 'play' }
]

/** Post next keeps the account the clip is shown with. */
const keptAccount = (post: Post, accounts: Channel[]) => accounts.find((a) => a.id === post.account)?.id

async function queueLocalJobClip(
  post: Post,
  accountId: string
): Promise<{ ok: boolean; text: string }> {
  if (!post.job) return { ok: false, text: 'No local video for this clip.' }
  if (!accountId) return { ok: false, text: 'Pick an account first.' }
  try {
    const res = await api.jobResults(post.job.id)
    const out = res.render?.outputs?.find((o) => o.clip === post.job!.clip)
    const file = out?.path
    if (!file) return { ok: false, text: 'Rendered clip file not found on disk.' }
    const queued = await bot.clipQueue(file, accountId, {
      campaign: post.campaignKey ?? undefined,
      title: post.title ?? undefined
    })
    if (!queued.ok) {
      return { ok: false, text: queued.error || 'Could not queue clip in posting bot.' }
    }
    return { ok: true, text: 'Queued for posting.' }
  } catch (err) {
    return { ok: false, text: err instanceof Error ? err.message : 'Could not queue clip.' }
  }
}

const canDrop = (post: Post) => Boolean(post.clipId) && post.state !== 'paid' && post.state !== 'approved'
const published = (post: Post) => isPosted(post) && !['posting', 'unconfirmed', 'lost'].includes(post.state)
const CARD_WARNINGS = new Set<Post['state']>(['rejected', 'not_submitted', 'blocked', 'failed', 'unconfirmed', 'lost'])

function ClipCard({ post, title, account, go, onOpen }: {
  post: Post
  title: string
  account: string | null
  go: Go
  onOpen: (confirmDrop?: boolean) => void
}) {
  const openBtnRef = useRef<HTMLButtonElement>(null)
  const platform = platformName(post.platform)
  const date = whenOf(post)
  const label = clipDate(date)
  const seconds = post.duration != null && post.duration > 0 ? Math.round(post.duration) : null
  const duration = seconds === null ? null : `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`
  const warning = post.needsAccount ? 'Choose account'
    : CARD_WARNINGS.has(post.state) ? STATE_WORDS[post.state]
    : post.payReason?.code === 'below_min_views' ? 'Below minimum views'
    : post.payReason?.code === 'low_engagement' ? 'Low engagement'
    : null
  const menu: RowMenuItem[] = [{ id: 'details', label: 'View details', onSelect: () => onOpen() }]
  const url = post.url
  const campaign = post.campaign
  if (url) menu.push({ id: 'open', label: 'Open post', onSelect: () => openLink(url) })
  if (campaign) menu.push({ id: 'campaign', label: 'Campaign', onSelect: () => go('campaigns', campaign) })
  if (canDrop(post)) menu.push({ id: 'drop', label: 'Drop...', danger: true, onSelect: () => onOpen(true) })

  return (
    <li className="dk-clip-card">
      <div className="dk-clip-card-head">
        <strong title={title}>{title}</strong>
        {account && <span className="dk-clip-account" title={account}>{account}</span>}
        {(campaign || post.rate !== null || label) && (
          <span className="dk-clip-card-meta">
            {campaign && <span className="dk-clip-campaign" title={campaign}>{campaign}</span>}
            {post.rate !== null && <span className="dk-clip-rate" title="Pay per 1,000 views">{fmtRate(post.rate)} CPM</span>}
            {label && <time dateTime={date ?? undefined}>{label}</time>}
          </span>
        )}
      </div>
      <div className="dk-clip-card-foot">
        <div className="dk-clip-summary">
          {warning ? (
            <span className={post.state === 'rejected' ? 'dk-clip-warning dk-clip-rejected' : 'dk-clip-warning'}>
              <Icon name="alert" />{warning}
            </span>
          ) : (
            <State state={post.state} />
          )}
          {post.views !== null && (
            <span className="dk-clip-views"><Icon name="eye" />{plural(post.views, 'view')}</span>
          )}
        </div>
        <button
          ref={openBtnRef}
          type="button"
          className="dk-btn dk-btn-icon dk-clip-open"
          aria-haspopup="dialog"
          aria-label={`View details for ${title}`}
          title="View details"
          onClick={(event) => {
            event.currentTarget.focus({ preventScroll: true })
            onOpen()
          }}
        >
          <Icon name="arrowRight" />
        </button>
        <RowMoreMenu accountLabel={title} items={menu} />
      </div>
      <div
        className="dk-clip-image"
        onClick={() => {
          openBtnRef.current?.focus({ preventScroll: true })
          onOpen()
        }}
      >
        <Thumb src={post.thumb} fallbacks={post.thumbFallbacks} platform={post.platform} portrait placeholder={title} />
        <span className="dk-clip-platform" title={platform}>
          <Icon name={platformIcon(post.platform)} />
          <span className="dk-hide">{platform}</span>
        </span>
        {duration && <span className="dk-clip-duration" aria-label={`Duration ${duration}`}>{duration}</span>}
      </div>
    </li>
  )
}

function ClipDialog({
  post,
  name,
  now,
  go,
  accounts,
  appeal,
  canEdit,
  onEdit,
  onChanged,
  onClose,
  confirmDropOnOpen
}: {
  post: Post
  name: string
  now: number
  go: Go
  accounts: Channel[]
  appeal: AppealItem | null
  canEdit: (post: Pick<Post, 'job'> & { editable?: boolean | null }) => boolean
  onEdit: (post: Pick<Post, 'job'> & { clipId?: string | null }) => void
  onChanged: () => void
  onClose: () => void
  confirmDropOnOpen: boolean
}) {
  const [jobState, setJobState] = useState<
    | { kind: 'loading' }
    | { kind: 'ready'; jobId: string; clipIndex: number }
    | { kind: 'unavailable'; reason: string }
  >({ kind: 'loading' })
  const [busyAction, setBusyAction] = useState<string | null>(null)
  const [confirmDrop, setConfirmDrop] = useState(confirmDropOnOpen)
  const [informationOpen, setInformationOpen] = useState(false)
  const online = published(post)
  const [actionResult, setActionResult] = useState<{ ok: boolean; text: string; undo?: boolean } | null>(null)
  const [queueAccount, setQueueAccount] = useState(() => accounts[0]?.id ?? '')

  const [nextAccount, setNextAccount] = useState(() => keptAccount(post, accounts) ?? (post.needsAccount ? accounts[0]?.id ?? 'any' : 'any'))
  const clipKey = post.clipId ?? null
  const shownEditRev = jobState.kind === 'ready' ? getEditRev(jobState.jobId, jobState.clipIndex) : undefined

  // Query clip-job through bridge (ED6)
  useEffect(() => {
    let alive = true
    if (post.editable === false) {
      setJobState({
        kind: 'unavailable',
        reason: 'Source files missing from disk.'
      })
    } else if (post.clipId) {
      setJobState({ kind: 'loading' })
      void clipJob(post.clipId).then((res: BridgeClipJobResponse) => {
        if (!alive) return
        if (res?.ok) {
          setJobState({ kind: 'ready', jobId: res.job_id, clipIndex: res.clip_index })
        } else if (post.job && canEdit(post)) {
          setJobState({ kind: 'ready', jobId: post.job.id, clipIndex: post.job.clip })
        } else if (res?.code === 'job_gone') {
          setJobState({
            kind: 'unavailable',
            reason: res.error || res.message || 'Source files missing from disk.'
          })
        } else if (res?.code === 'no_job') {
          setJobState({
            kind: 'unavailable',
            reason: res.error || res.message || 'No local job for this clip.'
          })
        } else {
          setJobState({
            kind: 'unavailable',
            reason: res?.error || res?.message || 'Cannot edit this clip.'
          })
        }
      })
    } else if (post.job && canEdit(post)) {
      setJobState({ kind: 'ready', jobId: post.job.id, clipIndex: post.job.clip })
    } else {
      setJobState({
        kind: 'unavailable',
        reason: 'Not linked to a local video on this computer.'
      })
    }
    return () => {
      alive = false
    }
  }, [post, canEdit])

  async function runAction(action: ClipAction) {
    if (!clipKey) {
      setActionResult({ ok: false, text: 'Bot actions are unavailable for this clip.' })
      return
    }
    setBusyAction(action)
    setActionResult(null)
    const res = await clipSet(clipKey, action, action === 'post_next' ? nextAccount || undefined : undefined)
    setBusyAction(null)
    if (res.ok) {
      setActionResult({
        ok: true,
        text:
          action === 'drop' ? 'Dropped.' : action === 'undo_drop' ? 'Back as it was.' : res.message || `Updated (${res.state || action}).`,
        undo: action === 'drop'
      })
      onChanged()
    } else {
      setActionResult({
        ok: false,
        text: res.error || res.message || `Action "${action}" failed.`
      })
    }
  }

  async function runQueueLocal() {
    setBusyAction('queue_local')
    setActionResult(null)
    const res = await queueLocalJobClip(post, queueAccount)
    setBusyAction(null)
    setActionResult(res)
    if (res.ok) onChanged()
  }

  const editClip = jobState.kind === 'ready'
    ? () => {
        onClose()
        onEdit({ job: { id: jobState.jobId, clip: jobState.clipIndex }, clipId: post.clipId })
      }
    : null
  const badge = adLabelBadge(post.adLabel)
  const more: RowMenuItem[] = []
  if (online && editClip) more.push({ id: 'edit', label: 'Open in editor', onSelect: editClip })
  if (online && (badge || post.raw)) {
    more.push({ id: 'information', label: informationOpen ? 'Hide clip information' : 'Clip information', onSelect: () => setInformationOpen((open) => !open) })
  }
  if (canDrop(post)) more.push({ id: 'drop', label: 'Drop...', danger: true, onSelect: () => setConfirmDrop(true) })
  const hasExtra =
    !online ||
    Boolean(actionResult) ||
    (informationOpen && Boolean(badge || post.raw)) ||
    (confirmDrop && canDrop(post))

  return (
    <PostSheet
      post={post}
      now={now}
      accountLabel={name}
      go={go}
      publishedLayout={online}
      more={more.length > 0 ? <RowMoreMenu accountLabel={clipName(post, name, now)} items={more} disabled={busyAction !== null} /> : null}
      onEdit={online ? null : editClip}
      onAppeal={
        post.state === 'rejected'
          ? () => {
              onClose()
              go('appeals', appeal?.submission_id)
            }
          : null
      }
      onClose={onClose}
      extra={
        hasExtra ? (
        <div className="ed-clip-controls">
          {!online && jobState.kind === 'loading' && (
            <p className="ed-clip-note">Checking local job...</p>
          )}
          {!online && jobState.kind === 'unavailable' && (
            <p className="ed-clip-note" data-no-job-reason>
              {jobState.reason}
            </p>
          )}

          {!online && clipKey && (() => {
            const canPostNext = post.state === 'ready' || post.state === 'waiting' || Boolean(post.needsAccount)
            const visibleActions = CLIP_ACTIONS.filter(({ action }) => {
              if (action === 'approve') return post.state === 'held' && !post.needsAccount
              if (action === 'hold') return post.state === 'ready' || post.state === 'waiting' || post.state === 'posting'
              if (action === 'post_next') return canPostNext
              if (action === 'retry') return post.state === 'failed' || post.state === 'blocked' || (post.state === 'held' && !post.needsAccount)
              return true
            })
            return visibleActions.length > 0 ? (
              <div className="ed-clip-actions-row" aria-label="Clip queue actions">
                {canPostNext && accounts.length > 0 && !post.warmup && (
                  <label className="ed-clip-account">
                    {post.needsAccount && <span>Choose account</span>}
                    <select
                      aria-label={post.needsAccount ? 'Choose account' : 'Account to post next on'}
                      value={nextAccount}
                      disabled={busyAction !== null}
                      onChange={(e) => setNextAccount(e.target.value)}
                    >
                      <option value="any">Any account</option>
                      {accounts.map((a) => (
                        <option key={a.id} value={a.id}>
                          {a.name}
                        </option>
                      ))}
                    </select>
                  </label>
                )}
                {visibleActions.map(({ action, label, icon }) => (
                  <button
                    key={action}
                    type="button"
                    data-clip-action={action}
                    className="ed-btn ed-btn-sm"
                    disabled={busyAction !== null}
                    onClick={() => void runAction(action)}
                  >
                    <Icon name={icon} />
                    {busyAction === action ? `${label}...` : label}
                  </button>
                ))}
              </div>
            ) : null
          })()}

          {!clipKey && post.state === 'made' && post.job && accounts.length > 0 && (
            <div className="ed-clip-actions-row" aria-label="Send local clip to bot">
              <span className="ux-inline-queue">
                <select
                  aria-label="Account to queue for"
                  value={queueAccount}
                  onChange={(e) => setQueueAccount(e.target.value)}
                >
                  {accounts.map((a) => (
                    <option key={a.id} value={a.id}>
                      {a.name}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  className="ed-btn ed-btn-sm ed-btn-primary"
                  disabled={busyAction !== null || !queueAccount}
                  onClick={() => void runQueueLocal()}
                >
                  {busyAction === 'queue_local' ? 'Sending...' : 'Send to bot'}
                </button>
              </span>
            </div>
          )}

          {!online && !clipKey && !(post.state === 'made' && post.job && accounts.length > 0) && (
            <p className="ed-clip-note">Bot actions are unavailable for this clip.</p>
          )}

          {actionResult && (
            <p
              className={`ed-clip-result ${actionResult.ok ? 'ed-clip-result-ok' : 'ed-clip-result-err'}`}
              data-clip-action-result
              role="status"
            >
              {actionResult.text}
              {actionResult.undo && (
                <>
                  {' '}
                  <button
                    type="button"
                    className="ed-btn ed-btn-sm"
                    data-clip-action="undo_drop"
                    disabled={busyAction !== null}
                    onClick={() => void runAction('undo_drop')}
                  >
                    Undo
                  </button>
                </>
              )}
            </p>
          )}

          {(!online || informationOpen) && badge && (
            <div className="ux-detail-adlabel">
              <span className={badge.warn ? 'ux-ad-badge ux-ad-warn' : 'ux-ad-badge'}>{badge.text}</span>
            </div>
          )}
          {online && informationOpen && post.raw && (
            <details>
              <summary>Technical details</summary>
              <code>{post.raw}</code>
            </details>
          )}
          {confirmDrop && canDrop(post) && (
            <div className="dk-drop-confirm" role="group" aria-label="Drop clip">
              <span>Drop this clip from the bot queue?</span>
              <button
                type="button"
                data-clip-action="drop"
                className="ed-btn ed-btn-sm ed-btn-danger"
                disabled={busyAction !== null}
                onClick={() => {
                  setConfirmDrop(false)
                  void runAction('drop')
                }}
              >
                Drop
              </button>
              <button type="button" className="ed-btn ed-btn-sm" onClick={() => setConfirmDrop(false)}>Cancel</button>
            </div>
          )}

          {!online && clipKey && (
            <ClipCaptionAndPostPanel
              clipId={clipKey}
              accounts={accounts.map((a) => ({ id: a.id, label: a.name, platform: a.platform }))}
              defaultAccountId={post.account || null}
              allowPostNow={!isPosted(post) && jobState.kind !== 'loading'}
              uncertainAccountId={post.state === 'unconfirmed' || post.state === 'lost' ? post.account : undefined}
              preparePost={jobState.kind === 'ready' ? () => preparePostingRender({
                jobId: jobState.jobId,
                clipIndex: jobState.clipIndex,
                clipId: clipKey,
                postNow: true,
                expectedRev: shownEditRev
              }) : undefined}
              onChanged={onChanged}
            />
          )}
        </div>
        ) : null
      }
    />
  )
}

function Payouts({ market, desk, go }: { market: Market; desk: Desk | null; go: Go }) {
  const { earnings, connections, busy, claiming, sync, openPayouts } = market
  const rows = useMemo(
    () => buildVisiblePayouts(earnings, connections, desk?.payouts?.sites),
    [earnings, connections, desk?.payouts?.sites]
  )
  const claimableTotal = useMemo(() => totalClaimableUsd(rows), [rows])
  const hasAnyClaimable = rows.some((r) => r.can_claim)
  const firstClaimableKey = rows.find((r) => r.can_claim)?.marketplace ?? null
  const now = Date.now()

  return (
    <section className="dk-part" aria-label="Payouts">
      <div className="po-head">
        <div className="po-summary">
          {claimableTotal !== null && claimableTotal > 0 ? (
            <strong className="po-summary-ready" data-testid="payouts-total-claimable">
              {fmtUsd(claimableTotal)} ready to claim
            </strong>
          ) : (
            <p className="dk-hint">
              {rows.length > 0 ? 'Nothing ready to claim yet.' : 'Connect a marketplace to track and claim payouts.'}
            </p>
          )}
        </div>
        <Btn icon="refresh" main={!hasAnyClaimable && rows.length > 0} onClick={sync} disabled={busy === 'sync'}>
          {busy === 'sync' ? 'Syncing...' : 'Sync payouts'}
        </Btn>
      </div>

      {rows.length === 0 ? (
        <div className="po-empty" data-testid="payouts-empty">
          <p>No marketplace has a sign-in or money yet.</p>
          <Btn icon="plug" main onClick={() => go('campaigns')}>
            Connect platforms
          </Btn>
        </div>
      ) : (
        <ul className="po-list" data-testid="payouts-list">
          {rows.map((row) => {
            const waitingNote = fmtWaitingDetail(row)
            const factsLine = fmtPayoutFactsLine(row)
            const hasDetails = Boolean(row.setup_note || row.timing_note || row.history_url || row.settings_url)
            const opening = claiming === row.marketplace
            const isPrimaryClaim = row.can_claim && row.marketplace === firstClaimableKey
            const isSecondaryClaim = row.can_claim && !isPrimaryClaim
            return (
              <li
                key={row.marketplace}
                className={row.can_claim ? 'po-card po-card-ready' : 'po-card'}
                data-testid={`payout-row-${row.marketplace}`}
              >
                <div className="po-card-main">
                  <div className="po-site">
                    <div className="po-site-head">
                      <span className="po-site-name">{row.label}</span>
                      {row.can_claim && <span className="po-tag po-tag-ready">Ready to claim</span>}
                      {row.new_clips_enabled === false && row.marketplace === 'contentrewards' && (
                        <span className="po-tag">Off for new clips</span>
                      )}
                    </div>
                    <span className="po-meta">
                      {row.read && row.last_synced_at
                        ? `Read ${fmtAge(row.last_synced_at, now)}`
                        : row.sync_supported === false && row.sync_reason
                          ? row.sync_reason
                          : 'Not read yet'}
                    </span>
                  </div>

                  <dl className="po-nums">
                    <div>
                      <dt>Ready to claim</dt>
                      <dd
                        className={
                          !row.read || row.ready_to_claim_usd === null
                            ? 'po-num-unread'
                            : row.can_claim
                              ? 'po-num-ready'
                              : undefined
                        }
                      >
                        <span>{fmtPayoutAmount(row.ready_to_claim_usd, row.read)}</span>
                        {row.requirement && <span className="po-tag po-tag-req">{row.requirement}</span>}
                      </dd>
                    </div>
                    <div>
                      <dt>Waiting</dt>
                      <dd className={!row.read || row.waiting_usd === null ? 'po-num-unread' : undefined}>
                        <span>{fmtPayoutAmount(row.waiting_usd, row.read)}</span>
                      </dd>
                      {waitingNote && <span className="po-sub">{waitingNote}</span>}
                    </div>
                    <div>
                      <dt>Paid out</dt>
                      <dd className={!row.read || row.paid_out_usd === null ? 'po-num-unread' : undefined}>
                        <span>{fmtPayoutAmount(row.paid_out_usd, row.read)}</span>
                      </dd>
                    </div>
                  </dl>

                  <div className="po-act">
                    <Btn
                      icon="open"
                      main={isPrimaryClaim}
                      className={isSecondaryClaim ? 'po-claim-secondary' : undefined}
                      disabled={opening}
                      data-testid={`payout-action-${row.marketplace}`}
                      onClick={() => {
                        if (row.bot_browser_allowed === false) {
                          openLink(row.payout_url)
                        } else {
                          void openPayouts(row.marketplace)
                        }
                      }}
                    >
                      {opening ? 'Opening...' : row.can_claim ? 'Claim' : 'Open payouts'}
                    </Btn>
                  </div>
                </div>

                {(factsLine || hasDetails) && (
                  <div className="po-card-foot">
                    {factsLine && <span className="po-facts">{factsLine}</span>}
                    {hasDetails && (
                      <details className="po-details" data-testid={`payout-details-${row.marketplace}`}>
                        <summary>Setup and payout rules</summary>
                        <div className="po-details-body">
                          {row.setup_note && <p>{row.setup_note}</p>}
                          {row.timing_note && <p>{row.timing_note}</p>}
                          {row.checked_on && <p className="po-checked">Site rules checked {row.checked_on}</p>}
                        </div>
                      </details>
                    )}
                  </div>
                )}
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}

export default function Clips({ feed, market, go, campaign, canEdit, onEdit }: Props) {
  const appeals = useAppeals(feed)
  const appealItems = appeals.data?.items ?? []
  const { status, desk, now, reading } = feed
  const [view, setView] = useState<View>(
    campaign === READY_VIEW ? 'ready' : campaign === VIEWS_VIEW ? 'views' : campaign === PAYOUTS_VIEW ? 'payouts' : 'clips'
  )
  const [reels, setReels] = useState<LoopOverview | null>(null)
  const [reelsDone, setReelsDone] = useState(!isTauriRuntime())
  const [account, setAccount] = useState<string | null>(null)
  const [filter, setFilter] = useState<Filter>(FILTERS[0])
  const [only, setOnly] = useState(
    campaign === PAYOUTS_VIEW || campaign === VIEWS_VIEW || campaign === READY_VIEW ? null : campaign
  )
  const [order, setOrder] = useState<Order>('new')
  const [shown, setShown] = useState(PAGE)
  const [open, setOpen] = useState<{ post: Post; confirmDrop: boolean } | null>(null)
  const openClip = (post: Post, confirmDrop = false) => setOpen({ post, confirmDrop })
  const { load } = market

  useEffect(() => {
    if (campaign === READY_VIEW) {
      setView('ready')
      setOnly(null)
    } else if (campaign === VIEWS_VIEW) {
      setView('views')
      setOnly(null)
    } else if (campaign === PAYOUTS_VIEW) {
      setView('payouts')
      setOnly(null)
    } else if (campaign) {
      setView('clips')
      setOnly(campaign)
    } else {
      setView('clips')
    }
  }, [campaign])

  useEffect(() => {
    if (!isTauriRuntime()) return
    load('earnings')
  }, [load])

  useEffect(() => {
    if (!isTauriRuntime()) return
    api.igOverview().then(setReels).catch(() => undefined).finally(() => setReelsDone(true))
  }, [view])

  const rows = useMemo(
    () => clipRows(status, reels, market.earnings?.submissions ?? [], mediaUrl),
    [status, reels, market.earnings]
  )
  const otherAccounts = feed.otherComputer?.configured ? feed.otherComputer.accounts : undefined
  const accounts = useMemo(() => channels(rows, status, otherAccounts), [rows, status, otherAccounts])
  const selectedAccount = accounts.find((a) => a.id === account)
  const page = selectedAccount?.url ?? null
  const nameOf = (id: string) => accounts.find((a) => a.id === id)?.name ?? id
  const here = rows.filter(
    (r) => (account === null || r.account === account) && (only === null || r.campaign === only)
  )
  const list = sortRows(here.filter(filter.fits), order)
  const selected = open && (rows.find((post) => post.id === open.post.id) ?? open.post)
  const campaignOptions = [...new Set(rows.flatMap((row) => row.campaign ?? []).concat(only ?? []))]
    .sort((a, b) => a.localeCompare(b))
  const waiting = rows.length === 0 && ((reading && !desk) || !reelsDone)

  // CL10: an unread list is not an empty one
  const noStored = desk && !status?.stored_clips ? 'Saved bot clips unavailable' : null
  const unknown = !desk
    ? feed.errorCode === 'no_accounts' ? null : 'Clip list could not be loaded.'
    : !status?.posts && !status?.recent_posts
      ? 'Bot sent no post list.'
      : noStored && `${noStored}.`

  const missing = [
    status && !status.posts && desk?.views.posts != null && desk.views.posts > (status.recent_posts?.length ?? 0)
      ? `Showing ${fmtCount(status.recent_posts?.length ?? 0)} of ${plural(desk.views.posts, 'post')}`
      : null,
    noStored && (desk?.clips.ready != null ? `${noStored} (${fmtCount(desk.clips.ready)} ready)` : noStored),
    status?.posts_omitted ? `${plural(status.posts_omitted, 'older post')} omitted` : null,
    status?.stored_clips_omitted ? `${fmtCount(status.stored_clips_omitted)} more clips not shown` : null
  ].filter(Boolean)

  return (
    <Shell here="clips" go={go} feed={feed} viewsActive={view === 'views'}>
      <main className={view === 'clips' ? 'dk-main dk-main-list dk-main-clips' : 'dk-main dk-main-list'}>
        <div className="dk-head">
          <h1>Clips</h1>
          <div className="dk-tabs" role="group" aria-label="View">
            {VIEWS.map(([id, label, icon]) => (
              <button key={id} type="button" aria-pressed={view === id} onClick={() => setView(id)}>
                <Icon name={icon} />
                {label}
              </button>
            ))}
          </div>
        </div>

        {view === 'ready' && <ReadyForYou />}
        {view === 'payouts' && (
          <>
            {market.error && (
              <p className="dk-problem" role="alert">
                {market.error}
              </p>
            )}
            {market.notice && (
              <p className="dk-note" role="status">
                {market.notice}
              </p>
            )}
            <Payouts market={market} desk={desk} go={go} />
          </>
        )}
        {view === 'views' && <ViewsTab feed={feed} />}
        {view === 'score' && <ScoreCheck canEdit={canEdit} onEdit={onEdit} />}

        {view === 'clips' && waiting && <div className="dk-ghost" aria-busy="true" aria-label="Reading clips" />}
        {view === 'clips' && !waiting && rows.length === 0 && (
          <div className="dk-blank">
            <h2>
              {!unknown
                ? 'No clips yet'
                : desk && (status?.posts || status?.recent_posts)
                  ? 'Stored clips unavailable'
                  : 'Clips unavailable'}
            </h2>
            <p>{unknown ?? 'Clips from Studio and linked posts appear here.'}</p>
            <Btn icon="cut" main={feed.errorCode !== 'no_accounts'} onClick={() => go('studio')}>
              Go to Studio
            </Btn>
          </div>
        )}
        {view === 'clips' && rows.length > 0 && (
          <>
            {accounts.length > 0 && (
              <div className="dk-channels dk-clip-accounts" role="group" aria-label="Account">
                <button type="button" aria-pressed={account === null} onClick={() => setAccount(null)}>
                  All accounts
                </button>
                {accounts.map((a) => (
                  <button
                    key={a.id}
                    type="button"
                    title={[a.name, reachLabel(a.reach), reachViews(a.reach)].filter(Boolean).join(' · ')}
                    aria-pressed={account === a.id}
                    onClick={() => setAccount(a.id)}
                  >
                    <Icon name={platformIcon(a.platform)} />
                    <span>{a.name}</span>
                    {a.reach?.state === 'likely_shadowbanned' && (
                      <span className="dk-clip-reach-dot" aria-label="Likely shadowbanned" role="img" />
                    )}
                  </button>
                ))}
              </div>
            )}

            <ReachDetails reach={selectedAccount?.reach} advicePlatform={selectedAccount?.platform} />

            <div className="dk-tools dk-clip-tools">
              <div className="dk-chips" role="group" aria-label="State">
                {FILTERS.map((f) => (
                  <button key={f.name} type="button" aria-pressed={filter === f} onClick={() => setFilter(f)}>
                    {f.name} <span>{fmtCount(here.filter(f.fits).length)}</span>
                  </button>
                ))}
              </div>
              {page && <Btn icon="open" aria-label="Open channel" onClick={() => openLink(page)} />}
              <label className="dk-pick dk-clip-campaign-filter">
                <span className="dk-hide">Campaign</span>
                <select value={only ?? ''} onChange={(e) => setOnly(e.target.value || null)}>
                  <option value="">All campaigns</option>
                  {campaignOptions.map((name) => <option key={name} value={name}>{name}</option>)}
                </select>
              </label>
              <label className="dk-pick">
                <span className="dk-hide">Order</span>
                <select value={order} onChange={(e) => setOrder(e.target.value as Order)}>
                  <option value="new">Newest first</option>
                  <option value="views">Most viewed first</option>
                </select>
              </label>
            </div>

            {list.filter((p) => p.views !== null && Number.isFinite(Date.parse(p.postedAt ?? ''))).length > 1 && (
              <details className="dk-clip-timeline">
                <summary>Views over time</summary>
                <Timeline rows={list} now={now} onOpen={openClip} />
              </details>
            )}

            {list.length === 0 ? (
              <p className="dk-clear">No clip matches this filter</p>
            ) : (
              <ul className="dk-clip-grid" aria-label="Clips">
                {list.slice(0, shown).map((post) => (
                  <ClipCard
                    key={post.id}
                    post={post}
                    title={clipName(post, nameOf(post.account), now)}
                    account={post.account ? nameOf(post.account) : null}
                    go={go}
                    onOpen={(confirmDrop) => openClip(post, confirmDrop)}
                  />
                ))}
              </ul>
            )}
            {list.length > shown && (
              <Btn icon="clips" className="dk-more" onClick={() => setShown(shown + PAGE)}>
                Show {fmtCount(Math.min(PAGE, list.length - shown))} more
              </Btn>
            )}
            {missing.length > 0 && <p className="dk-hint">{missing.join('. ')}.</p>}
          </>
        )}
      </main>

      {selected && (
        <ClipDialog
          key={selected.id}
          post={selected}
          name={nameOf(selected.account)}
          now={now}
          go={go}
          accounts={accounts}
          appeal={findAppealForPost(selected, appealItems)}
          canEdit={canEdit}
          onEdit={onEdit}
          onChanged={() => feed.read()}
          confirmDropOnOpen={open?.confirmDrop ?? false}
          onClose={() => setOpen(null)}
        />
      )}
    </Shell>
  )
}
