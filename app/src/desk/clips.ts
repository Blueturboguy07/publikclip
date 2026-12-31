// Clips: every post and stored clip in one list, from the bot, from the Instagram link and from the
// marketplaces of this app. Rules CL1 to CL12 in docs/INVARIANTS.md.
import type { LoopLinked, LoopOverview, MarketplaceSubmissionRow } from '../types'
import { accountName, bareHandle } from './accounts'
import { accountViews, allPosts, clean, httpsOnly, isWarmup, jobOf, num, pictureOf, text, whenOf, youtubeThumb } from './model'
import type { Post, PostState, Views } from './model'
import type { OtherComputerAccount } from '../accounts/bridge'
import type { AccountReach, RawStatus, RawStored } from './types'

/** CL1: one address for one post. Host without www, no query, no trailing slash. YouTube and Instagram by their id. */
export function postKey(url: string | null | undefined): string | null {
  if (!url) return null
  try {
    const u = new URL(url)
    const host = u.hostname.toLowerCase().replace(/^(www|m)\./, '')
    const parts = u.pathname.split('/').filter(Boolean)
    if (host === 'youtu.be' && parts[0]) return `yt:${parts[0]}`
    if (host === 'youtube.com') {
      const id = ['shorts', 'embed', 'live'].includes(parts[0]) ? parts[1] : u.searchParams.get('v')
      if (id) return `yt:${id}`
    }
    if (host === 'instagram.com') {
      const i = parts.findIndex((p) => p === 'reel' || p === 'reels' || p === 'p' || p === 'tv')
      if (i >= 0 && parts[i + 1]) return `ig:${parts[i + 1]}`
    }
    if (host === 'tiktok.com' && parts[1] === 'video' && parts[2]) return `tt:${parts[2]}`
    return `${host}/${parts.join('/')}`
  } catch {
    return null
  }
}

const jobKey = (job: Post['job']) => (job ? `${job.id}:${job.clip}` : null)

const blank = (id: string): Post => ({
  id,
  account: '',
  platform: '',
  title: null,
  campaign: null,
  campaignKey: null,
  warmup: false,
  unpaid: false,
  clipId: null,
  state: 'unknown',
  reason: null,
  raw: null,
  views: null,
  viewsAt: null,
  postedAt: null,
  triedAt: null,
  heldAt: null,
  estimate: null,
  need: null,
  needExact: false,
  rate: null,
  marketViews: null,
  net: null,
  paid: null,
  trend: [],
  job: null,
  editable: null,
  url: null,
  thumb: null
})

const STORED: Record<string, Post['state']> = { ready: 'ready', held: 'held', blocked: 'blocked' }

/** CL11: the note on a stored clip, for a reader who knows the accounts by name */
function storedWhy(why: unknown, status: RawStatus): string | null {
  const sent = text(why)
  if (!sent) return null
  if (/^held by hand\.?$/i.test(sent)) return 'No reason written down'
  const ids = new Set([...(status.accounts ?? []), ...(status.post_plan ?? [])].flatMap((a) => text(a.account) ?? []))
  const plain = sent
    .replace(/^held by hand: */i, '')
    .replace(/^(hand-made, *|rule: *)/i, '')
    .replace(/[\w.-]*\w/g, (word) => (ids.has(word) ? accountName(word, status) : word))
  return plain ? plain[0].toUpperCase() + plain.slice(1) : sent
}

/** CL12: held only until its turn comes. An older bot says so only in words. */
const TURN = /, waits for its slot\s*\.?\s*$/i
const waits = (c: RawStored) => {
  if (c.state !== 'held') return false
  const code = text(c.why_code)
  return code ? code === 'waits_for_slot' : TURN.test(text(c.why) ?? '')
}

function addPictures(row: Post, candidates: (string | null)[]) {
  const sources = new Set([row.thumb, ...(row.thumbFallbacks ?? []), ...candidates].filter((src): src is string => Boolean(src)))
  const [thumb, ...fallbacks] = sources
  row.thumb = thumb ?? null
  row.thumbFallbacks = fallbacks.length > 0 ? fallbacks : undefined
}

const fromStored = (c: RawStored, i: number, status: RawStatus): Post => ({
  ...blank(`clip:${c.clip_id ?? i}`),
  account: text(c.account) ?? '',
  platform: text(c.platform)?.toLowerCase() ?? '',
  title: text(c.title),
  campaign: isWarmup(c) ? null : text(c.campaign),
  campaignKey: isWarmup(c) ? null : text(c.campaign_key),
  warmup: isWarmup(c),
  clipId: text(c.clip_id),
  state: waits(c) ? 'waiting' : (STORED[c.state ?? ''] ?? 'unknown'),
  reason: storedWhy(waits(c) ? text(c.why)?.replace(TURN, '') : c.why, status),
  postedAt: text(c.made_at),
  duration: num(c.duration_s) || null,
  heldAt: c.state === 'held' ? text(c.held_at) : null,
  job: jobOf(c.job_id, c.clip_index),
  needsAccount: c.state === 'held' && text(c.why_code) === 'reserved_account',
  editable: typeof c.editable === 'boolean' ? c.editable : null,
  adLabel: text(c.ad_label),
  thumb: pictureOf(c.thumb_url)
})

const isoOf = (epoch: number | null | undefined) => (epoch ? new Date(epoch * 1000).toISOString() : null)

function reelTrend(r: LoopLinked): Post['trend'] {
  if (!r.posted_at) return []
  return r.snapshots.flatMap((s) =>
    s.age_hours === null || num(s.views) === null
      ? []
      : [{ at: new Date(r.posted_at! * 1000 + s.age_hours * 3_600_000).toISOString(), views: num(s.views)! }]
  )
}

/** CL4 */
function subState(s: string): PostState {
  if (s === 'approved' || s === 'paid' || s === 'pending' || s === 'rejected') return s
  return 'unknown'
}

/**
 * CL8: a failed try is a row only when nothing newer stands for its clip: no post, no stored clip, no later try. The
 * bot lists posts newest first, `rows` keeps that order.
 */
function withoutOldTries(rows: Post[], stored: Set<string>): Post[] {
  const online = new Set(rows.flatMap((r) => (r.state !== 'failed' && r.clipId ? [r.clipId] : [])))
  const tried = new Set<string>()
  return rows.filter((r) => {
    if (r.state !== 'failed' || !r.clipId) return true
    if (online.has(r.clipId) || stored.has(r.clipId) || tried.has(r.clipId)) return false
    tried.add(r.clipId)
    return true
  })
}

/**
 * CL2: rows of the bot come first and win. An Instagram link or a submission of the same post only fills what the
 * bot does not know; one without a match is a row of its own. A rendered clip of this app that is neither posted nor
 * stored at the bot is listed as made here.
 */
export function clipRows(
  sent: RawStatus | null,
  reels: LoopOverview | null,
  subs: MarketplaceSubmissionRow[],
  fileUrl: (path: string) => string
): Post[] {
  const status = sent && clean(sent)
  // CL8: "posting failed" says less than the failed try itself
  const kept = new Set((status?.stored_clips ?? []).flatMap((c) => (c.clip_id && c.why_code !== 'post_failed' ? [c.clip_id] : [])))
  const rows: Post[] = status ? withoutOldTries(allPosts(status).map((p) => ({ ...p })), kept) : []
  const posted = new Map(rows.flatMap((p) => (p.clipId ? [[p.clipId, p] as const] : [])))
  const localPicture = (path: string | null) => {
    if (!path) return null
    return /^(?:\/(?!\/)|[a-z]:[/\\])/i.test(path) ? fileUrl(path) || null : pictureOf(path)
  }
  for (const row of rows) addPictures(row, [localPicture(row.clipThumbPath ?? null)])
  for (const [i, c] of (status?.stored_clips ?? []).entries()) {
    const post = c.clip_id ? posted.get(c.clip_id) : undefined
    const row = post ?? fromStored(c, i, status!)
    addPictures(row, [pictureOf(c.thumb_url), localPicture(text(c.thumb_path))])
    if (!post) rows.push(row)
  }
  const find = (url: string | null, job: Post['job']) => {
    const u = postKey(url)
    const j = jobKey(job)
    return rows.find((r) => u !== null && postKey(r.url) === u) ?? rows.find((r) => j !== null && jobKey(r.job) === j)
  }

  for (const r of reels?.linked ?? []) {
    const job = jobOf(r.job_id, r.clip_index)
    const url = httpsOnly(r.permalink)
    let row = find(url, job)
    if (!row) {
      row = { ...blank(`reel:${r.media_id ?? jobKey(job)}`), platform: 'instagram', account: bareHandle(reels?.username) && `@${bareHandle(reels?.username)}` }
      rows.push(row)
    }
    row.title ??= text(r.summary) ?? text(r.caption)
    row.views ??= num(r.metrics?.views)
    row.duration ??= num(r.clip_duration) || null
    row.likes ??= num(r.metrics?.likes)
    row.comments ??= num(r.metrics?.comments)
    row.viewsAt ??= row.views === null ? null : isoOf(reels?.last_synced_at)
    row.postedAt ??= isoOf(r.posted_at)
    row.url ??= url
    addPictures(row, [localPicture(r.ig_thumb), localPicture(r.clip_thumb)])
    row.job ??= job
    if (row.trend.length === 0) row.trend = reelTrend(r)
  }

  for (const s of subs) {
    const url = httpsOnly(s.post_url)
    // CL3: the table stores 0 for "never read", so its numbers count only after a sync
    const read = Boolean(s.last_synced_at)
    let row = find(url, null)
    if (!row) {
      row = { ...blank(`sub:${s.id}`), platform: s.platform, campaign: text(s.campaign_title), url, postedAt: text(s.submitted_at) }
      rows.push(row)
    }
    if (row.state === 'unknown' || row.state === 'not_submitted') row.state = subState(s.cr_status)
    // OP15, OP22: a warm-up and an unpaid clip have no campaign, whatever was handed in
    if (!row.warmup && !row.unpaid) row.campaign ??= text(s.campaign_title)
    row.reason ??= text(s.rejection_note)
    row.marketViews ??= read ? num(s.marketplace_views) : null
    // The submission reports the total threshold for payment.
    const threshold = read ? num(s.views_to_min) : null
    if (row.need === null && threshold) {
      row.need = threshold
      row.needExact = true
    }
    addPictures(row, [youtubeThumb(url)])
    row.net ??= read && (s.cr_status === 'approved' || s.cr_status === 'paid') ? num(s.accrued_net_usd) : null
  }

  for (const r of reels?.unlinked ?? []) {
    const url = httpsOnly(r.permalink)
    const row = url && find(url, null)
    if (row) {
      addPictures(row, [localPicture(r.thumb)])
      row.duration ??= num(r.duration_s) || null
    }
  }

  for (const c of reels?.clip_library ?? []) {
    const job = jobOf(c.job_id, c.clip_index)
    const key = jobKey(job)
    const known = key ? rows.filter((row) => jobKey(row.job) === key) : []
    if (known.length > 0) {
      const thumb = localPicture(c.thumb)
      for (const row of known) {
        addPictures(row, [thumb])
        row.title ??= text(c.summary)
        row.duration ??= num(c.duration) || null
      }
      continue
    }
    if (c.linked) continue
    rows.push({ ...blank(`made:${c.job_id}:${c.clip_index}`), title: text(c.summary), state: 'made', job, thumb: localPicture(c.thumb), duration: num(c.duration) || null })
  }
  return rows
}

export const isPosted = (p: Post) => !['ready', 'waiting', 'held', 'blocked', 'made', 'failed'].includes(p.state)

export interface Filter {
  name: string
  fits: (p: Post) => boolean
}

const among = (name: string, ...states: Post['state'][]): Filter => ({ name, fits: (p) => states.includes(p.state) })

/** CL9: always these eight. A row that only "All" holds shows its state itself. */
export const FILTERS: Filter[] = [
  { name: 'All', fits: () => true },
  among('Ready', 'ready', 'posting'),
  among('Waiting', 'waiting'),
  among('Held', 'held'),
  among('Pending', 'pending'),
  among('Approved', 'approved'),
  among('Paid', 'paid'),
  among('Problems', 'rejected', 'not_submitted', 'blocked', 'unconfirmed', 'lost', 'failed', 'unknown')
]

export interface Channel {
  id: string
  name: string
  platform: string
  clips: number
  views: Views
  reach?: AccountReach | null
  /** its page on the platform */
  url: string | null
}

/** CL5: the accounts of the list. Views are the bot's own total for the account when sent, else unknown. */
export function channels(rows: Post[], sent: RawStatus | null, otherAccounts?: OtherComputerAccount[]): Channel[] {
  const status = sent && clean(sent)
  const ids = new Set([...(status?.post_plan ?? []).map((p) => p.account ?? ''), ...(status?.accounts ?? []).map((a) => a.account ?? ''), ...rows.map((r) => r.account)])
  ids.delete('')
  return [...ids].map((id) => {
    const own = rows.filter((r) => r.account === id)
    const total = status?.accounts?.find((a) => a.account === id)
    return {
      id,
      name: accountName(id, status, otherAccounts?.find((a) => a.id === id)),
      platform: own[0]?.platform || (status?.post_plan?.find((p) => p.account === id)?.platform ?? total?.platform ?? ''),
      clips: own.length,
      views: accountViews(id, status),
      url: httpsOnly(total?.url),
      reach: total?.reach ?? otherAccounts?.find((a) => a.id === id)?.reach
    }
  })
}

export type Order = 'new' | 'views'

/** CL6: newest first or most viewed first; a clip without the number comes last. */
export function sortRows(rows: Post[], order: Order): Post[] {
  const key = (p: Post) => (order === 'views' ? (p.views ?? -1) : Date.parse(whenOf(p) ?? '') || 0)
  return [...rows].sort((a, b) => key(b) - key(a))
}
