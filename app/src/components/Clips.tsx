import { useEffect, useMemo, useState } from 'react'
import { api } from '../api'
import type { LoopOverview } from '../types'
import { channels, clipRows, FILTERS, isPosted, sortRows } from '../desk/clips'
import type { Filter, Order } from '../desk/clips'
import {
  clipName,
  fmtAge,
  fmtCount,
  fmtUsd,
  isShort,
  meter,
  partWords,
  plural,
  whenOf
} from '../desk/model'
import type { Post } from '../desk/model'
import { sourceName } from '../desk/campaigns'
import {
  Btn,
  Icon,
  Meter,
  needWords,
  platformIcon,
  platformName,
  PostSheet,
  Shell,
  State,
  Thumb
} from '../desk/ui'
import type { Go } from '../desk/ui'
import { openLink } from '../desk/source'
import type { DeskFeed } from '../desk/useDesk'
import type { Market } from '../desk/useMarket'
import Timeline from '../desk/Timeline'
import { clipJob, clipSet, isTauriRuntime, mediaUrl } from '../editor/bridge'
import type { BridgeClipJobResponse, ClipAction } from '../editor/types'
import '../editor/editor.css'
import ScoreCheck from './ScoreCheck'

/** Clips: every post and every stored clip, what became of it, and the way into the editor. */

interface Props {
  feed: DeskFeed
  market: Market
  go: Go
  /** show only the clips of this campaign */
  campaign: string | null
  canEdit: (post: Pick<Post, 'job'> & { editable?: boolean | null }) => boolean
  onEdit: (post: Pick<Post, 'job'> & { clipId?: string | null }) => void
}

type View = 'clips' | 'payouts' | 'score'
const VIEWS: [View, string][] = [
  ['clips', 'All clips'],
  ['payouts', 'Payouts'],
  ['score', 'Score check']
]
const PAGE = 60

const CLIP_ACTIONS: { action: ClipAction; label: string; danger?: boolean }[] = [
  { action: 'approve', label: 'Approve' },
  { action: 'hold', label: 'Hold' },
  { action: 'drop', label: 'Drop', danger: true },
  { action: 'retry', label: 'Retry' },
  { action: 'post_next', label: 'Post next' }
]

function Row({
  post,
  top,
  name,
  now,
  onOpen
}: {
  post: Post
  top: number
  name: string
  now: number
  onOpen: () => void
}) {
  const posted = isPosted(post)
  const short = isShort(post)
  const title = clipName(post, name, now)
  const subline = [
    post.title && post.campaign,
    post.warmup && !posted && 'Warm-up',
    !post.title && !post.campaign && name ? platformName(post.platform) : name || (!post.reason && 'No account yet')
  ]
    .filter(Boolean)
    .join(', ')
  return (
    <li>
      <button type="button" className="dk-row dk-row-clip" onClick={onOpen}>
        <Thumb src={post.thumb} platform={post.platform} />
        <span className="dk-row-main">
          <strong title={title}>{title}</strong>
          <span title={subline || undefined}>{subline}</span>
        </span>
        <span className="dk-row-num">
          {posted && (
            <>
              <span className={post.views === null ? 'dk-none' : 'dk-big'}>
                {post.views === null ? 'Not read' : fmtCount(post.views)}
              </span>
              {post.views !== null && !short && <Meter part={meter(post.views, top)} />}
              {short && <small>of {needWords(post.need, post.needExact)} views needed</small>}
            </>
          )}
        </span>
        <span className="dk-row-state">
          <State state={post.state} />
          {post.reason && <small>{post.reason}</small>}
        </span>
        <span className="dk-row-age">{whenOf(post) ? fmtAge(whenOf(post), now) : ''}</span>
      </button>
    </li>
  )
}

function ClipDialog({
  post,
  name,
  now,
  go,
  canEdit,
  onEdit,
  onChanged,
  onClose
}: {
  post: Post
  name: string
  now: number
  go: Go
  canEdit: (post: Pick<Post, 'job'> & { editable?: boolean | null }) => boolean
  onEdit: (post: Pick<Post, 'job'> & { clipId?: string | null }) => void
  onChanged: () => void
  onClose: () => void
}) {
  const [jobState, setJobState] = useState<
    | { kind: 'loading' }
    | { kind: 'ready'; jobId: string; clipIndex: number }
    | { kind: 'unavailable'; reason: string }
  >({ kind: 'loading' })
  const [busyAction, setBusyAction] = useState<ClipAction | null>(null)
  const [actionResult, setActionResult] = useState<{ ok: boolean; text: string } | null>(null)

  const clipKey = post.clipId ?? null

  // Query clip-job through bridge (ED6)
  useEffect(() => {
    let alive = true
    if (post.editable === false) {
      setJobState({
        kind: 'unavailable',
        reason: 'Source files for this clip are no longer on disk.'
      })
    } else if (post.clipId) {
      setJobState({ kind: 'loading' })
      void clipJob(post.clipId).then((res: BridgeClipJobResponse) => {
        if (!alive) return
        if (res.ok) {
          setJobState({ kind: 'ready', jobId: res.job_id, clipIndex: res.clip_index })
        } else if (res.code === 'job_gone') {
          setJobState({
            kind: 'unavailable',
            reason:
              res.error ||
              res.message ||
              'Source files for this clip are no longer on disk.'
          })
        } else if (res.code === 'no_job') {
          setJobState({
            kind: 'unavailable',
            reason:
              res.error ||
              res.message ||
              'This clip has no local job on this computer.'
          })
        } else if (post.job && canEdit(post)) {
          setJobState({ kind: 'ready', jobId: post.job.id, clipIndex: post.job.clip })
        } else {
          setJobState({
            kind: 'unavailable',
            reason:
              res.error ||
              res.message ||
              'Cannot open this clip in the editor.'
          })
        }
      })
    } else if (post.job && canEdit(post)) {
      setJobState({ kind: 'ready', jobId: post.job.id, clipIndex: post.job.clip })
    } else {
      setJobState({
        kind: 'unavailable',
        reason: 'This clip is not linked to a local job on this computer.'
      })
    }
    return () => {
      alive = false
    }
  }, [post, canEdit])

  async function runAction(action: ClipAction) {
    if (!clipKey) {
      setActionResult({ ok: false, text: 'This clip has no clip id for bot actions.' })
      return
    }
    setBusyAction(action)
    setActionResult(null)
    const res = await clipSet(clipKey, action)
    setBusyAction(null)
    if (res.ok) {
      setActionResult({
        ok: true,
        text: res.message || `Updated (${res.state || action}).`
      })
      onChanged()
    } else {
      setActionResult({
        ok: false,
        text: res.error || res.message || `Action "${action}" failed.`
      })
    }
  }

  return (
    <PostSheet
      post={post}
      now={now}
      accountLabel={name}
      go={go}
      onEdit={
        jobState.kind === 'ready'
          ? () => {
              onClose()
              onEdit({ job: { id: jobState.jobId, clip: jobState.clipIndex }, clipId: post.clipId })
            }
          : null
      }
      onClose={onClose}
      extra={
        <div className="ed-clip-controls">
          {jobState.kind === 'loading' && (
            <p className="ed-clip-note">Checking local job...</p>
          )}
          {jobState.kind === 'unavailable' && (
            <p className="ed-clip-note" data-no-job-reason>
              {jobState.reason}
            </p>
          )}

          <div className="ed-clip-actions-row" aria-label="Clip queue actions">
            {CLIP_ACTIONS.map(({ action, label, danger }) => (
              <button
                key={action}
                type="button"
                data-clip-action={action}
                className={`ed-btn ed-btn-sm ${danger ? 'ed-btn-danger' : ''}`}
                disabled={busyAction !== null || !clipKey}
                onClick={() => void runAction(action)}
              >
                {busyAction === action ? `${label}...` : label}
              </button>
            ))}
          </div>

          {actionResult && (
            <p
              className={`ed-clip-result ${actionResult.ok ? 'ed-clip-result-ok' : 'ed-clip-result-err'}`}
              data-clip-action-result
              role="status"
            >
              {actionResult.text}
            </p>
          )}
        </div>
      }
    />
  )
}

function Payouts({ market }: { market: Market }) {
  const { earnings, busy, sync } = market
  return (
    <section className="dk-part">
      <div className="dk-part-head">
        <p className="dk-hint">What this computer submitted itself</p>
        <Btn icon="refresh" main onClick={sync} disabled={busy === 'sync'}>
          {busy === 'sync' ? 'Reading' : 'Read marketplaces'}
        </Btn>
      </div>
      <table className="dk-table">
        <thead>
          <tr>
            <th scope="col">Marketplace</th>
            <th scope="col">Paid out</th>
            <th scope="col">Approved, after fee</th>
            <th scope="col">Approved, before fee</th>
            <th scope="col">Wallet</th>
            <th scope="col">Approved</th>
            <th scope="col">Pending</th>
            <th scope="col">Rejected</th>
            <th scope="col">Read</th>
          </tr>
        </thead>
        <tbody>
          {['contentrewards', 'clipster', 'vyro'].map((name) => {
            const b = earnings?.by_marketplace?.[name]
            const read = Boolean(b?.last_synced_at)
            const usd = (v: number | undefined) => fmtUsd(read ? (v ?? null) : null)
            const n = (v: number | undefined) => fmtCount(read ? (v ?? null) : null)
            return (
              <tr key={name} className={read ? undefined : 'dk-table-never'}>
                <th scope="row">{sourceName(name)}</th>
                <td>{usd(b?.paid_usd)}</td>
                <td>{usd(b?.accrued_net_usd)}</td>
                <td>{usd(b?.accrued_gross_usd)}</td>
                <td>{usd(b?.wallet_balance_usd)}</td>
                <td>{n(b?.approved)}</td>
                <td>{n(b?.pending)}</td>
                <td>{n(b?.rejected)}</td>
                <td>{read ? fmtAge(b!.last_synced_at, Date.now()) : 'Never'}</td>
              </tr>
            )
          })}
          {earnings && Object.values(earnings.by_marketplace ?? {}).some((b) => b.last_synced_at) && (
            <tr className="dk-sum">
              <th scope="row">Together</th>
              <td>{fmtUsd(earnings.paid_usd)}</td>
              <td>{fmtUsd(earnings.accrued_net_usd)}</td>
              <td>{fmtUsd(earnings.accrued_gross_usd)}</td>
              <td />
              <td>{fmtCount(earnings.approved)}</td>
              <td>{fmtCount(earnings.pending)}</td>
              <td>{fmtCount(earnings.rejected)}</td>
              <td />
            </tr>
          )}
        </tbody>
      </table>
    </section>
  )
}

export default function Clips({ feed, market, go, campaign, canEdit, onEdit }: Props) {
  const { status, desk, now, reading } = feed
  const [view, setView] = useState<View>('clips')
  const [reels, setReels] = useState<LoopOverview | null>(null)
  const [reelsDone, setReelsDone] = useState(!isTauriRuntime())
  const [account, setAccount] = useState<string | null>(null)
  const [filter, setFilter] = useState<Filter>(FILTERS[0])
  const [only, setOnly] = useState(campaign)
  const [order, setOrder] = useState<Order>('new')
  const [shown, setShown] = useState(PAGE)
  const [open, setOpen] = useState<Post | null>(null)
  const { load } = market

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
  const accounts = useMemo(() => channels(rows, status), [rows, status])
  const page = accounts.find((a) => a.id === account)?.url ?? null
  const nameOf = (id: string) => accounts.find((a) => a.id === id)?.name ?? id
  const here = rows.filter(
    (r) => (account === null || r.account === account) && (only === null || r.campaign === only)
  )
  const list = sortRows(here.filter(filter.fits), order)
  const top = Math.max(0, ...list.map((r) => r.views ?? 0))
  const waiting = rows.length === 0 && ((reading && !desk) || !reelsDone)

  // CL10: an unread list is not an empty one
  const noStored =
    desk && !status?.stored_clips
      ? `The bot ${status?.stored_clips === null ? 'could not read its stored clips' : 'does not send its stored clips'}`
      : null
  const unknown = !desk
    ? 'They show when the bot can be read.'
    : !status?.posts && !status?.recent_posts
      ? 'The bot sent no list of its posts.'
      : noStored && `${noStored}.`

  const missing = [
    status && !status.posts && desk?.views.posts != null && desk.views.posts > (status.recent_posts?.length ?? 0)
      ? `The bot sends its ${fmtCount(status.recent_posts?.length ?? 0)} newest of ${plural(desk.views.posts, 'post')}`
      : null,
    noStored && (desk?.clips.ready != null ? `${noStored}, ${fmtCount(desk.clips.ready)} ${desk.clips.ready === 1 ? 'is' : 'are'} ready` : noStored),
    status?.posts_omitted
      ? (status.posts_omitted === 1 ? 'The oldest post was left out by the bot' : `The ${fmtCount(status.posts_omitted)} oldest posts were left out by the bot`)
      : null,
    status?.stored_clips_omitted
      ? `${plural(status.stored_clips_omitted, 'more stored clip', 'more stored clips')} ${status.stored_clips_omitted === 1 ? 'was' : 'were'} left out by the bot`
      : null
  ].filter(Boolean)

  return (
    <Shell here="clips" go={go} feed={feed}>
      <main className="dk-main dk-main-list">
        <div className="dk-head">
          <h1>Clips</h1>
          <div className="dk-tabs" role="group" aria-label="View">
            {VIEWS.map(([id, label]) => (
              <button key={id} type="button" aria-pressed={view === id} onClick={() => setView(id)}>
                {label}
              </button>
            ))}
          </div>
        </div>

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
            <Payouts market={market} />
          </>
        )}
        {view === 'score' && <ScoreCheck canEdit={canEdit} onEdit={onEdit} />}

        {view === 'clips' && waiting && <div className="dk-ghost" aria-busy="true" aria-label="Reading the clips" />}
        {view === 'clips' && !waiting && rows.length === 0 && (
          <div className="dk-blank">
            <h2>
              {!unknown
                ? 'No clips yet'
                : desk && (status?.posts || status?.recent_posts)
                  ? 'Stored clips are unknown'
                  : 'Clips are unknown'}
            </h2>
            <p>{unknown ?? 'Clips you make in Studio and posts you link show up here.'}</p>
            <Btn icon="cut" main onClick={() => go('studio')}>
              Go to Studio
            </Btn>
          </div>
        )}
        {view === 'clips' && rows.length > 0 && (
          <>
            {accounts.length > 1 && (
              <div className="dk-channels ed-channels" role="group" aria-label="Account">
                <button type="button" title="All accounts" aria-pressed={account === null} onClick={() => setAccount(null)}>
                  <strong title="All accounts">
                    <span className="ed-channel-name" title="All accounts">All accounts</span>
                  </strong>
                  <span>
                    {desk?.views.withWarmups == null
                      ? plural(rows.length, 'clip')
                      : plural(desk.views.withWarmups, 'view')}
                  </span>
                </button>
                {accounts.map((a) => {
                  const part = a.views.total !== null ? partWords(a.views) : null
                  return (
                    <button
                      key={a.id}
                      type="button"
                      title={a.name}
                      aria-pressed={account === a.id}
                      onClick={() => setAccount(a.id)}
                    >
                      <strong title={a.name}>
                        <Icon name={platformIcon(a.platform)} />
                        <span className="ed-channel-name" title={a.name}>
                          {a.name}
                        </span>
                      </strong>
                      <span>
                        {a.views.total === null ? plural(a.clips, 'clip') : plural(a.views.total, 'view')}
                      </span>
                      {part && <span title={part}>{part}</span>}
                    </button>
                  )
                })}
              </div>
            )}

            <Timeline rows={list} now={now} onOpen={setOpen} />

            <div className="dk-tools">
              <div className="dk-chips" role="group" aria-label="State">
                {FILTERS.map((f) => (
                  <button key={f.name} type="button" aria-pressed={filter === f} onClick={() => setFilter(f)}>
                    {f.name} <span>{fmtCount(here.filter(f.fits).length)}</span>
                  </button>
                ))}
                {only !== null && (
                  <button
                    type="button"
                    aria-pressed="true"
                    onClick={() => setOnly(null)}
                    aria-label={`Show clips of all campaigns, now only ${only}`}
                  >
                    {only} <Icon name="close" />
                  </button>
                )}
              </div>
              {page && (
                <Btn icon="open" onClick={() => openLink(page)}>
                  Open channel
                </Btn>
              )}
              <label className="dk-pick">
                Order
                <select value={order} onChange={(e) => setOrder(e.target.value as Order)}>
                  <option value="new">Newest first</option>
                  <option value="views">Most viewed first</option>
                </select>
              </label>
            </div>

            {list.length === 0 ? (
              <p className="dk-clear">No clip fits this choice</p>
            ) : (
              <ul className="dk-rows ed-clips-list">
                {list.slice(0, shown).map((p) => (
                  <Row
                    key={p.id}
                    post={p}
                    top={top}
                    name={nameOf(p.account)}
                    now={now}
                    onOpen={() => setOpen(p)}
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

      {open && (
        <ClipDialog
          key={open.id}
          post={open}
          name={nameOf(open.account)}
          now={now}
          go={go}
          canEdit={canEdit}
          onEdit={onEdit}
          onChanged={() => feed.read()}
          onClose={() => setOpen(null)}
        />
      )}
    </Shell>
  )
}
