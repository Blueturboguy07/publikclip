// Pure Views tab logic: preference storage, truthful payout wording, refresh merging,
// per-account summaries and fallback mapping (UX400-UX407 in docs/INVARIANTS.md).
import type { OtherComputerStatusSuccess } from '../accounts/bridge'
import { postKey } from './clips'
import { fmtCount, fmtUsd, num, text } from './model'
import type {
  EngagementStatus,
  RawPost,
  RawStatus,
  ViewsAccountSummary,
  ViewsRefreshRowResult,
  ViewsRow,
  ViewsSort,
  ViewsTotals
} from './types'

export const VIEWS_ACCOUNT_KEY = 'views.account'
export const VIEWS_SORT_KEY = 'views.sort'
export const VIEWS_SORTS: { id: ViewsSort; label: string }[] = [
  { id: 'views', label: 'Views' },
  { id: 'newest', label: 'Newest' },
  { id: 'earnings', label: 'Earnings' },
  { id: 'likes', label: 'Likes' },
  { id: 'engagement', label: 'Ratio' },
  { id: 'account', label: 'Account' }
]

const VALID_SORTS = new Set<ViewsSort>(['views', 'newest', 'earnings', 'likes', 'engagement', 'account'])

export interface ViewsPrefs {
  account: string | null
  sort: ViewsSort
}

export function loadViewsPrefs(): ViewsPrefs {
  try {
    const rawAccount = localStorage.getItem(VIEWS_ACCOUNT_KEY)
    const rawSort = localStorage.getItem(VIEWS_SORT_KEY) as ViewsSort | null
    return {
      account: rawAccount && rawAccount !== 'all' ? rawAccount : null,
      sort: rawSort && VALID_SORTS.has(rawSort) ? rawSort : 'views'
    }
  } catch {
    return { account: null, sort: 'views' }
  }
}

export function saveViewsPrefs(account: string | null, sort: ViewsSort): void {
  try {
    localStorage.setItem(VIEWS_ACCOUNT_KEY, account ?? 'all')
    localStorage.setItem(VIEWS_SORT_KEY, sort)
  } catch {
    // storage disabled or full
  }
}

export interface EarningsLabel {
  text: string
  tag: string | null
  tone: 'paid' | 'approved' | 'estimate' | 'short' | 'zero' | 'unknown'
}

export const isRowSettled = (r: ViewsRow): boolean =>
  r.market_status === 'approved' ||
  r.payout_status === 'paid' ||
  r.payout_status === 'complete' ||
  r.payout_status === 'completed' ||
  (r.net_usd ?? 0) > 0 ||
  (r.paid_usd ?? 0) > 0

export const isRowRejected = (r: ViewsRow): boolean =>
  r.market_status === 'rejected' || r.market_status === 'missing_on_cr' || r.submission === 'rejected'

/**
 * UX402: truthful money wording for one post.
 * Below the minimum always shows "$0, needs N views" and never raw views * rate.
 */
export function formatRowEarnings(r: ViewsRow): EarningsLabel {
  if (r.warmup) return { text: '$0', tag: 'Warm-up', tone: 'zero' }
  if (r.unpaid) return { text: '$0', tag: 'Unpaid', tone: 'zero' }
  if (isRowRejected(r)) return { text: '$0', tag: 'Rejected', tone: 'zero' }
  if (r.paid_usd !== null && r.paid_usd > 0) {
    return { text: fmtUsd(r.paid_usd), tag: 'Paid', tone: 'paid' }
  }
  if (isRowSettled(r)) {
    const settledAmt = r.net_usd ?? r.paid_usd
    if (settledAmt !== null) {
      return { text: fmtUsd(settledAmt), tag: 'Approved', tone: 'approved' }
    }
  }
  if (r.views !== null && r.need !== null && r.views < r.need) {
    return {
      text: `$0, needs ${fmtCount(r.need)} views`,
      tag: null,
      tone: 'short'
    }
  }
  if (r.views === null || r.need === null) return { text: 'Unknown', tag: null, tone: 'unknown' }
  if (r.engagement_status === 'below' && r.min_engagement_pct != null) {
    return {
      text: `$0, needs ${formatReqPct(r.min_engagement_pct)} eng.`,
      tag: null,
      tone: 'short'
    }
  }
  if (r.earned_usd !== null) {
    if (r.earned_usd === 0) {
      return { text: '$0', tag: null, tone: 'zero' }
    }
    return { text: `~${fmtUsd(r.earned_usd)}`, tag: 'Est.', tone: 'estimate' }
  }
  return { text: 'Unknown', tag: null, tone: 'unknown' }
}

export interface EngagementLabel {
  text: string
  sub: string | null
  tone: 'ok' | 'below' | 'neutral' | 'unknown'
  title: string
}

export function formatReqPct(pct: number): string {
  return `${Number(pct.toFixed(2))}%`
}

/**
 * UX408 / UX409: compute per-post engagement ratio and status matching bot VW11/VW12.
 * Unknown ratio (views == 0 or likes == null) is always 'unknown', never 'ok' or 'below'.
 */
export function computeEngagement(
  views: number | null,
  likes: number | null,
  comments: number | null,
  requiredPct: number | null
): {
  engagement_pct: number | null
  engagement_likes_only: boolean
  engagement_status: EngagementStatus
} {
  if (views === null || views <= 0 || likes === null || likes < 0) {
    return {
      engagement_pct: null,
      engagement_likes_only: false,
      engagement_status: 'unknown'
    }
  }
  const hasComments = comments !== null && comments >= 0
  const likesOnly = !hasComments
  const numer = hasComments ? likes + comments : likes
  const raw = (100 * numer) / views
  const pct = Math.round(raw * 10000) / 10000
  if (requiredPct === null || !(requiredPct > 0 && requiredPct <= 100)) {
    return {
      engagement_pct: pct,
      engagement_likes_only: likesOnly,
      engagement_status: 'ok'
    }
  }
  // Exact scaled integer comparison for up to 4 decimal places on requiredPct
  const scale = 10000
  const reqScaled = Math.round(requiredPct * scale)
  const below = 100 * numer * scale < reqScaled * views
  return {
    engagement_pct: pct,
    engagement_likes_only: likesOnly,
    engagement_status: below ? 'below' : 'ok'
  }
}

/**
 * UX409: display wording for a post's engagement ratio.
 * Below a stated minimum renders exact "0.14%, needs 0.75%".
 * Unknown ratio renders neutral "-" and is never styled as pass or fail.
 */
export function formatEngagement(r: ViewsRow): EngagementLabel {
  if (r.engagement_pct == null || r.engagement_status === 'unknown') {
    return {
      text: '-',
      sub: null,
      tone: 'unknown',
      title: 'Engagement ratio unknown'
    }
  }
  const sub = r.engagement_likes_only ? 'likes only' : null
  if (r.engagement_status === 'below' && r.min_engagement_pct != null) {
    const pctStr =
      Number(r.engagement_pct.toFixed(2)) >= r.min_engagement_pct
        ? r.engagement_pct.toFixed(3)
        : r.engagement_pct.toFixed(2)
    const reqStr = formatReqPct(r.min_engagement_pct)
    const srcNote = r.min_engagement_source ? ` (${r.min_engagement_source})` : ''
    return {
      text: `${pctStr}%, needs ${reqStr}`,
      sub,
      tone: 'below',
      title: `${pctStr}% engagement is below the ${reqStr} minimum${srcNote}`
    }
  }
  const pctStr = `${r.engagement_pct.toFixed(2)}%`
  if (r.min_engagement_pct != null) {
    const reqStr = formatReqPct(r.min_engagement_pct)
    return {
      text: pctStr,
      sub,
      tone: 'ok',
      title: `${pctStr} engagement meets the ${reqStr} minimum${sub ? ' (likes only)' : ''}`
    }
  }
  return {
    text: pctStr,
    sub,
    tone: 'neutral',
    title: `${pctStr} engagement${sub ? ' (likes only, comments unknown)' : ''}`
  }
}

/** Format view change since the reading before. Returns null when no prior reading exists. */
export function formatViewsDelta(delta: number | null): { text: string; tone: 'up' | 'down' | 'flat' } | null {
  if (delta === null || !Number.isFinite(delta)) return null
  if (delta > 0) return { text: `+${fmtCount(delta)}`, tone: 'up' }
  if (delta < 0) return { text: `-${fmtCount(Math.abs(delta))}`, tone: 'down' }
  return { text: '+0', tone: 'flat' }
}

/** UX404: totals equal the exact sum of rows. */
export function summarizeViewsRows(rows: ViewsRow[]): ViewsTotals {
  let views = 0
  let viewsRead = 0
  let earn = 0
  let newestAt: string | null = null
  for (const r of rows) {
    if (r.views !== null) {
      views += r.views
      viewsRead += 1
    }
    if (r.earned_usd !== null) {
      earn += r.earned_usd
    }
    if (r.views_at && (!newestAt || r.views_at > newestAt)) {
      newestAt = r.views_at
    }
  }
  return {
    posts: rows.length,
    views_read: viewsRead,
    views,
    views_at: newestAt,
    earnings_usd: Math.round(earn * 100) / 100
  }
}

export function sortViewsRows(rows: ViewsRow[], sort: ViewsSort): ViewsRow[] {
  const ts = (s: string | null) => {
    if (!s) return Number.NEGATIVE_INFINITY
    const t = Date.parse(s)
    return Number.isFinite(t) ? t : Number.NEGATIVE_INFINITY
  }
  return [...rows].sort((a, b) => {
    if (sort === 'views') {
      if ((a.views === null) !== (b.views === null)) return a.views === null ? 1 : -1
      const dv = (b.views ?? 0) - (a.views ?? 0)
      if (dv !== 0) return dv
    } else if (sort === 'earnings') {
      if ((a.earned_usd === null) !== (b.earned_usd === null)) return a.earned_usd === null ? 1 : -1
      const de = (b.earned_usd ?? 0) - (a.earned_usd ?? 0)
      if (de !== 0) return de
    } else if (sort === 'likes') {
      if ((a.likes === null) !== (b.likes === null)) return a.likes === null ? 1 : -1
      const dl = (b.likes ?? 0) - (a.likes ?? 0)
      if (dl !== 0) return dl
      if ((a.views === null) !== (b.views === null)) return a.views === null ? 1 : -1
      const dv = (b.views ?? 0) - (a.views ?? 0)
      if (dv !== 0) return dv
    } else if (sort === 'engagement') {
      if ((a.engagement_pct === null) !== (b.engagement_pct === null)) return a.engagement_pct === null ? 1 : -1
      const dr = (b.engagement_pct ?? 0) - (a.engagement_pct ?? 0)
      if (dr !== 0) return dr
      if ((a.views === null) !== (b.views === null)) return a.views === null ? 1 : -1
      const dv = (b.views ?? 0) - (a.views ?? 0)
      if (dv !== 0) return dv
    } else if (sort === 'account') {
      const da = a.account.toLowerCase().localeCompare(b.account.toLowerCase())
      if (da !== 0) return da
      const dp = a.platform.toLowerCase().localeCompare(b.platform.toLowerCase())
      if (dp !== 0) return dp
    }
    const aTime = ts(a.posted_at)
    const bTime = ts(b.posted_at)
    if (aTime !== bTime) return bTime - aTime
    return b.id - a.id
  })
}

/** Merge incremental refresh results into visible rows as they come (UX405). */
export function mergeRefreshIntoRows(
  rows: ViewsRow[],
  results: Record<string, ViewsRefreshRowResult> | undefined
): ViewsRow[] {
  if (!results || Object.keys(results).length === 0) return rows
  let changed = false
  const next = rows.map((r) => {
    const upd = results[String(r.id)]
    if (!upd) return r
    changed = true
    const newViews = upd.views !== null ? upd.views : r.views
    const newPrev = upd.prev_views !== undefined ? upd.prev_views : r.prev_views
    const newDelta =
      upd.views_delta !== undefined
        ? upd.views_delta
        : newViews !== null && newPrev !== null
          ? newViews - newPrev
          : r.views_delta
    const newLikes = upd.status === 'ok' ? upd.likes : upd.likes !== null ? upd.likes : r.likes
    const newComments = upd.status === 'ok' ? upd.comments ?? null : upd.comments ?? r.comments
    const newViewsAt = upd.status === 'ok' && upd.read_at ? upd.read_at : r.views_at
    const newReadAt = upd.status === 'ok' ? upd.read_at ?? r.read_at : r.read_at
    const eng =
      upd.status === 'ok'
        ? computeEngagement(newViews, newLikes, newComments, r.min_engagement_pct)
        : {
            engagement_pct: r.engagement_pct,
            engagement_likes_only: r.engagement_likes_only,
            engagement_status: r.engagement_status
          }
    let newEarned = r.earned_usd
    if (!isRowSettled(r) && !r.warmup && !r.unpaid && !isRowRejected(r)) {
      if (newViews !== null && r.need !== null && newViews < r.need) {
        newEarned = 0
      } else if (eng.engagement_status === 'below') {
        newEarned = 0
      } else if (r.engagement_status === 'below' && newViews !== null && r.need !== null) {
        newEarned = r.est_usd // the minimum that held it at $0 is met now
      }
    }
    return {
      ...r,
      views: newViews,
      views_at: newViewsAt,
      prev_views: newPrev,
      views_delta: newDelta,
      likes: newLikes,
      comments: newComments,
      engagement_pct: eng.engagement_pct,
      engagement_likes_only: eng.engagement_likes_only,
      engagement_status: eng.engagement_status,
      offline: upd.offline,
      read_error: upd.error,
      read_at: newReadAt,
      earned_usd: newEarned
    }
  })
  return changed ? next : rows
}

export interface ViewsAccountGroup {
  summary: ViewsAccountSummary
  rows: ViewsRow[]
}

export function groupRowsByAccount(
  rows: ViewsRow[],
  accounts: ViewsAccountSummary[]
): ViewsAccountGroup[] {
  const meta = new Map(accounts.map((a) => [a.account, a]))
  const buckets = new Map<string, ViewsRow[]>()
  for (const r of rows) {
    const list = buckets.get(r.account) ?? []
    list.push(r)
    buckets.set(r.account, list)
  }
  const groups: ViewsAccountGroup[] = []
  for (const [acct, list] of buckets.entries()) {
    const existing = meta.get(acct)
    const sum = summarizeViewsRows(list)
    groups.push({
      summary: {
        account: acct,
        handle: existing?.handle || list[0]?.handle || acct,
        platform: existing?.platform || list[0]?.platform || '',
        ...sum
      },
      rows: list
    })
  }
  groups.sort((a, b) => a.summary.account.toLowerCase().localeCompare(b.summary.account.toLowerCase()))
  return groups
}

/** Graceful fallback when connected to an older bot without the views-list verb. */
export function fallbackViewsFromStatus(status: RawStatus | null): {
  rows: ViewsRow[]
  accounts: ViewsAccountSummary[]
  totals: ViewsTotals
} {
  const rawList: RawPost[] = Array.isArray(status?.posts)
    ? status!.posts!
    : Array.isArray(status?.recent_posts)
      ? status!.recent_posts!
      : []
  const handleByAcct = new Map<string, string>()
  for (const a of status?.accounts ?? []) {
    if (a.account && a.handle) handleByAcct.set(a.account, a.handle)
  }
  const rows: ViewsRow[] = []
  for (let i = 0; i < rawList.length; i++) {
    const p = rawList[i]
    const url = text(p.post_url) ?? text(p.url)
    const status = text(p.status)?.toLowerCase()
    if (status && ['pending', 'unknown', 'lost', 'failed', 'failed_safe'].includes(status)) continue
    if (!url && !['published', 'posted', 'removed', 'deleted', 'offline'].includes(status ?? '')) continue
    const views = num(p.views)
    const needVal = num(p.need) ?? num(p.min_views)
    const need = needVal && needVal > 0 ? needVal : null
    const hist = Array.isArray(p.history) ? p.history.filter((h) => num(h?.views) !== null) : []
    const prevViews =
      num(p.prev_views) ?? (hist.length >= 2 ? num(hist[hist.length - 2].views) : null)
    const delta =
      typeof p.views_delta === 'number' && Number.isFinite(p.views_delta)
        ? p.views_delta
        : views !== null && prevViews !== null ? views - prevViews : null
    const warmup = Boolean(p.warmup) || (text(p.campaign) ?? '').toLowerCase().startsWith('warm-up')
    const unpaid = Boolean(p.unpaid)
    const mStat = text(p.market_status)?.toLowerCase() ?? null
    const pStat = text(p.payout_status)?.toLowerCase() ?? null
    const sStat = text(p.submission)?.toLowerCase() ?? null
    const paidUsd = num(p.paid_usd)
    const netUsd = num(p.net_usd)
    const estPayable = num(p.est_payable_usd)
    const estUsd = num(p.est_usd)
    const excluded = warmup || unpaid || mStat === 'rejected' || mStat === 'missing_on_cr' || sStat === 'rejected'
    const settled =
      mStat === 'approved' ||
      pStat === 'paid' ||
      pStat === 'complete' ||
      pStat === 'completed' ||
      (netUsd ?? 0) > 0 ||
      (paidUsd ?? 0) > 0
    const likesVal = num(p.likes)
    const commentsVal = num(p.comments)
    const minEngPct = num(p.min_engagement_pct)
    const minEngSource = text(p.min_engagement_source)
    const computedEng = computeEngagement(views, likesVal, commentsVal, minEngPct)
    const engPct = p.engagement_pct !== undefined ? num(p.engagement_pct) : computedEng.engagement_pct
    const engLikesOnly =
      typeof p.engagement_likes_only === 'boolean'
        ? p.engagement_likes_only
        : computedEng.engagement_likes_only
    const rawEngStat = text(p.engagement_status)
    const engStat: EngagementStatus =
      engPct === null
        ? 'unknown'
        : rawEngStat === 'ok' || rawEngStat === 'below' || rawEngStat === 'unknown'
          ? rawEngStat
          : computedEng.engagement_status
    let earned: number | null = null
    if (excluded) earned = 0
    else if (paidUsd !== null && paidUsd > 0) earned = paidUsd
    else if (settled) earned = netUsd ?? paidUsd
    else if (views !== null && need !== null && views < need) earned = 0
    else if (engStat === 'below') earned = 0
    else if (views !== null && need !== null) earned = num(p.earned_usd) ?? estPayable ?? estUsd
    const acct = text(p.account) ?? ''
    rows.push({
      id: num(p.id) ?? num(Number(text(p.id) ?? NaN)) ?? i + 1,
      source_id: num(p.id) !== null ? String(p.id) : text(p.id),
      account: acct,
      handle: text(p.handle) ?? handleByAcct.get(acct) ?? acct,
      platform: text(p.platform) ?? '',
      title: text(p.title),
      campaign: text(p.campaign),
      campaign_key: text(p.campaign_key),
      warmup,
      unpaid,
      url: url ?? '',
      status: status ?? 'published',
      posted_at: text(p.posted_at),
      views,
      views_at: text(p.views_at),
      prev_views: prevViews,
      views_delta: delta,
      likes: likesVal,
      comments: commentsVal,
      engagement_pct: engPct,
      engagement_likes_only: engLikesOnly,
      min_engagement_pct: minEngPct,
      min_engagement_source: minEngSource,
      engagement_status: engStat,
      offline: Boolean(p.offline) || ['removed', 'deleted', 'offline'].includes(status ?? ''),
      read_error: text(p.read_error),
      read_at: text(p.read_at) ?? text(p.views_at),
      need,
      est_usd: estUsd,
      est_payable_usd: estPayable,
      net_usd: netUsd,
      paid_usd: paidUsd,
      earned_usd: earned,
      market_status: mStat,
      payout_status: pStat,
      submission: sStat,
      rejection_note: text(p.rejection_note),
      thumb_url: text(p.thumb_url)
    })
  }
  const accounts = groupRowsByAccount(rows, []).map((group) => group.summary)
  return { rows, accounts, totals: summarizeViewsRows(rows) }
}

export function viewsRowKey(row: ViewsRow): string | null {
  if (row.url) return postKey(row.url) ?? row.url
  const id = row.source_id === undefined ? String(row.id) : row.source_id
  return id === null ? null : `id:${id}`
}

export function mergeComputerViews(local: ViewsRow[], remote: ViewsRow[]): ViewsRow[] {
  const seen = new Set(local.map(viewsRowKey))
  return [...local, ...remote.filter((row) => {
    const key = viewsRowKey(row)
    if (key === null) return true
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })]
}

export function otherComputerViews(other: OtherComputerStatusSuccess | null | undefined) {
  if (!other?.configured) return { rows: [], unlisted: null }
  const rows = fallbackViewsFromStatus({
    posts: other.posts,
    accounts: other.accounts.map((a) => ({ account: a.id, handle: a.handle, platform: a.platform }))
  }).rows.map((row) => ({ ...row, remote: true }))
  const earnings = other.totals?.earnings
  const unlisted = rows.length === 0 && other.totals ? {
    posts: num(earnings?.posts),
    views_read: num(earnings?.tracked),
    views: num(earnings?.views_with_warmups) ?? (num(earnings?.tracked) === 0 ? null : num(earnings?.views)),
    views_at: text(earnings?.last_tracked),
    earnings_usd: num(earnings?.paid_usd)
  } : null
  return { rows, unlisted }
}
