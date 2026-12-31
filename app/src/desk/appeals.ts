// Appeals view model and formatting helpers. Pure functions, no clock and no network.
import { httpsOnly, text } from './model'
import type { Post } from './model'
import type { RawAppealChange, RawAppealSummaryItem, RawStatus } from './types'

export type AppealMode = 'auto' | 'ask' | 'off'

export type AppealState =
  | 'pending_evidence'
  | 'ready'
  | 'needs_review'
  | 'do_not_appeal'
  | 'skipped'
  | 'expired'
  | 'sending'
  | 'sent'
  | 'send_uncertain'
  | 'won'
  | 'lost'
  | string

export interface AppealFile {
  kind: 'pdf' | 'video' | 'picture' | string
  path: string
  name: string
  size_bytes: number
  exists: boolean
}

export interface AppealFeedback {
  action: string
  detail: string
  applied_at: string
}

export interface AppealItem {
  submission_id: string
  cr_submission_id: string | null
  post_id: number | null
  clip_id: string | null
  campaign_id: string | null
  campaign_title: string | null
  account_id: string | null
  platform: string | null
  clip_title: string | null
  post_url: string | null
  rejection_note: string | null
  category: string | null
  rejected_at: string | null
  deadline_at: string | null
  days_left: number | null
  deadline_passed: boolean
  state: AppealState
  verdict: string | null
  reasons: string[]
  risks: string[]
  missing: string[]
  next_time: string
  draft: string
  draft_len: number
  draft_max_chars?: number | null
  /** which version of the text this is; null from an older bot */
  draft_revision?: number | null
  /** the text that was really sent */
  sent_draft?: string | null
  send_block_reason?: string | null
  file_problem?: string | null
  files: AppealFile[]
  feedback: AppealFeedback | null
  reviewer: string | null
  case_id: string | null
  org_verified: boolean | null
  send_attempted_at: string | null
  sent_at: string | null
  already_tried: boolean
  can_send: boolean
  can_skip: boolean
  outcome: string | null
  outcome_reason: string | null
  outcome_at: string | null
  created_at: string | null
  updated_at: string | null
  /** true when read only from a remote status.json without local bot detail */
  remote_only?: boolean
}

export interface AppealSettings {
  mode: AppealMode
  about: string
}

export interface AppealChange {
  submission_id: string | null
  campaign_id: string | null
  account_id: string | null
  platform: string | null
  category: string | null
  action: string
  detail: string
  applied_at: string | null
}

export interface AppealsSnapshot {
  settings: AppealSettings
  total: number
  total_sent: number
  sent_today: number
  max_per_day: number
  counts: Record<string, number>
  items: AppealItem[]
  changes: AppealChange[]
  source: 'local' | 'remote'
}

export const ATTEMPTED_OR_FINAL_STATES = new Set([
  'sending',
  'sent',
  'send_uncertain',
  'won',
  'lost'
])

export type AppealTone = 'ok' | 'warn' | 'bad' | 'info' | 'dim'

export interface AppealStateDisplay {
  label: string
  tone: AppealTone
  why: string | null
}

function cleanString(v: unknown): string | null {
  return typeof v === 'string' && v.trim() ? v.trim() : null
}

function cleanStringList(v: unknown): string[] {
  if (!Array.isArray(v)) return []
  return v
    .map((x) => (typeof x === 'string' ? x.trim() : ''))
    .filter(Boolean)
}

function cleanNumber(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) ? v : null
}

export function cleanAppealMode(v: unknown): AppealMode {
  const mode = typeof v === 'string' ? v.trim().toLowerCase() : ''
  return mode === 'auto' || mode === 'off' ? mode : 'ask'
}

export function computeDaysLeft(deadlineAt: string | null, now: number): { days: number | null; passed: boolean } {
  if (!deadlineAt) return { days: null, passed: false }
  const t = Date.parse(deadlineAt)
  if (Number.isNaN(t)) return { days: null, passed: false }
  const diff = t - now
  if (diff <= 0) return { days: 0, passed: true }
  return { days: Math.ceil(diff / 86_400_000), passed: false }
}

export function cleanAppealItem(raw: unknown, now = Date.now()): AppealItem | null {
  if (!raw || typeof raw !== 'object') return null
  const r = raw as Record<string, unknown>
  const submission_id = cleanString(r.submission_id)
  if (!submission_id) return null

  const state = cleanString(r.state) ?? 'pending_evidence'
  const deadline_at = cleanString(r.deadline_at)
  const calc = computeDaysLeft(deadline_at, now)
  const days_left = cleanNumber(r.days_left) ?? calc.days
  const deadline_passed = typeof r.deadline_passed === 'boolean' ? r.deadline_passed : calc.passed

  const send_attempted_at = cleanString(r.send_attempted_at)
  const sent_at = cleanString(r.sent_at)
  const already_tried =
    typeof r.already_tried === 'boolean'
      ? r.already_tried
      : ATTEMPTED_OR_FINAL_STATES.has(state) || Boolean(send_attempted_at) || Boolean(sent_at)

  const draft = typeof r.draft === 'string' ? r.draft : ''
  const draft_len = cleanNumber(r.draft_len) ?? draft.trim().replace(/\r\n?/g, '\n').length
  const draft_max_chars = cleanNumber(r.draft_max_chars)
  const overLimit = draft_max_chars !== null && draft_len > draft_max_chars
  const send_block_reason = cleanString(r.send_block_reason) ??
    (overLimit ? `The draft is longer than ${draft_max_chars} characters.` : null)
  const verdict = cleanString(r.verdict)

  const files: AppealFile[] = Array.isArray(r.files)
    ? (r.files as unknown[])
        .slice(0, 5)
        .map((f): AppealFile | null => {
          if (!f || typeof f !== 'object') return null
          const fo = f as Record<string, unknown>
          const path = cleanString(fo.path)
          if (!path) return null
          return {
            kind: cleanString(fo.kind) ?? 'file',
            path,
            name: cleanString(fo.name) ?? path.split(/[\\/]/).pop() ?? path,
            size_bytes: Math.max(0, cleanNumber(fo.size_bytes) ?? 0),
            exists: fo.exists !== false
          }
        })
        .filter((x): x is AppealFile => x !== null)
    : []

  let feedback: AppealFeedback | null = null
  if (r.feedback && typeof r.feedback === 'object') {
    const fb = r.feedback as Record<string, unknown>
    const detail = cleanString(fb.detail)
    if (detail) {
      feedback = {
        action: cleanString(fb.action) ?? '',
        detail,
        applied_at: cleanString(fb.applied_at) ?? ''
      }
    }
  }

  const can_send = !r.remote_only && !already_tried && !deadline_passed && !send_block_reason &&
    (state === 'ready' || state === 'needs_review') && verdict !== 'do_not_appeal' &&
    Boolean(draft.trim()) && r.can_send !== false

  const can_skip =
    typeof r.can_skip === 'boolean'
      ? r.can_skip && !already_tried
      : !already_tried && state !== 'skipped' && state !== 'expired'

  return {
    submission_id,
    cr_submission_id: cleanString(r.cr_submission_id),
    post_id: cleanNumber(r.post_id),
    clip_id: cleanString(r.clip_id),
    campaign_id: cleanString(r.campaign_id),
    campaign_title: cleanString(r.campaign_title),
    account_id: cleanString(r.account_id),
    platform: cleanString(r.platform)?.toLowerCase() ?? null,
    clip_title: cleanString(r.clip_title),
    post_url: httpsOnly(cleanString(r.post_url)),
    rejection_note: cleanString(r.rejection_note),
    category: cleanString(r.category),
    rejected_at: cleanString(r.rejected_at),
    deadline_at,
    days_left,
    deadline_passed,
    state,
    verdict,
    reasons: cleanStringList(r.reasons),
    risks: cleanStringList(r.risks),
    missing: cleanStringList(r.missing),
    next_time: typeof r.next_time === 'string' ? r.next_time.trim() : '',
    draft,
    draft_len,
    draft_max_chars,
    draft_revision: cleanNumber(r.draft_revision),
    sent_draft: typeof r.sent_draft === 'string' && r.sent_draft.trim() ? r.sent_draft : null,
    send_block_reason,
    file_problem: cleanString(r.file_problem),
    files,
    feedback,
    reviewer: cleanString(r.reviewer),
    case_id: cleanString(r.case_id),
    org_verified: typeof r.org_verified === 'boolean' ? r.org_verified : null,
    send_attempted_at,
    sent_at,
    already_tried,
    can_send,
    can_skip,
    outcome: cleanString(r.outcome),
    outcome_reason: cleanString(r.outcome_reason),
    outcome_at: cleanString(r.outcome_at),
    created_at: cleanString(r.created_at),
    updated_at: cleanString(r.updated_at),
    remote_only: Boolean(r.remote_only)
  }
}

export function cleanAppealsResponse(raw: Record<string, unknown>, now = Date.now()): AppealsSnapshot {
  const s = raw.settings && typeof raw.settings === 'object' ? (raw.settings as Record<string, unknown>) : {}
  const settings: AppealSettings = {
    mode: cleanAppealMode(s.mode ?? raw.mode),
    about: typeof s.about === 'string' ? s.about.trim() : typeof raw.about === 'string' ? raw.about.trim() : ''
  }
  const items = Array.isArray(raw.items)
    ? raw.items.map((x) => cleanAppealItem(x, now)).filter((x): x is AppealItem => x !== null)
    : []
  const changes: AppealChange[] = Array.isArray(raw.changes)
    ? (raw.changes as unknown[])
        .map((c): AppealChange | null => {
          if (!c || typeof c !== 'object') return null
          const co = c as Record<string, unknown>
          const detail = cleanString(co.detail)
          if (!detail) return null
          return {
            submission_id: cleanString(co.submission_id),
            campaign_id: cleanString(co.campaign_id),
            account_id: cleanString(co.account_id),
            platform: cleanString(co.platform)?.toLowerCase() ?? null,
            category: cleanString(co.category),
            action: cleanString(co.action) ?? '',
            detail,
            applied_at: cleanString(co.applied_at)
          }
        })
        .filter((x): x is AppealChange => x !== null)
    : []
  const counts: Record<string, number> = {}
  if (raw.counts && typeof raw.counts === 'object') {
    for (const [k, v] of Object.entries(raw.counts as Record<string, unknown>)) {
      if (typeof v === 'number' && Number.isFinite(v)) counts[k] = v
    }
  }
  return {
    settings,
    total: cleanNumber(raw.total) ?? items.length,
    total_sent: cleanNumber(raw.total_sent) ?? 0,
    sent_today: cleanNumber(raw.sent_today) ?? 0,
    max_per_day: cleanNumber(raw.max_per_day) ?? 1,
    counts,
    items,
    changes,
    source: 'local'
  }
}

/** Build an AppealsSnapshot from a remote status.json when local bot detail is not present. */
export function appealsFromRawStatus(status: RawStatus | null, now = Date.now()): AppealsSnapshot | null {
  const ap = status?.appeals
  if (!ap || typeof ap !== 'object') return null

  const seen = new Set<string>()
  const rawItems: RawAppealSummaryItem[] = []
  for (const list of [ap.pending_review ?? [], ap.recent ?? []]) {
    for (const item of list) {
      const id = cleanString(item?.submission_id)
      if (!id || seen.has(id)) continue
      seen.add(id)
      rawItems.push(item)
    }
  }

  const posts = [...(status?.posts ?? []), ...(status?.recent_posts ?? [])]
  const campaigns = status?.campaigns ?? []
  const changesBySub = new Map<string, RawAppealChange>()
  const changes: AppealChange[] = []
  for (const c of ap.changes ?? []) {
    const detail = cleanString(c?.detail)
    if (!detail) continue
    const sid = cleanString(c?.submission_id)
    if (sid && !changesBySub.has(sid)) changesBySub.set(sid, c)
    changes.push({
      submission_id: sid,
      campaign_id: cleanString(c?.campaign_id),
      account_id: cleanString(c?.account_id),
      platform: cleanString(c?.platform)?.toLowerCase() ?? null,
      category: cleanString(c?.category),
      action: cleanString(c?.action) ?? '',
      detail,
      applied_at: cleanString(c?.applied_at)
    })
  }

  const items: AppealItem[] = rawItems
    .map((item) => {
      const sid = cleanString(item.submission_id)
      if (!sid) return null
      const crRef = cleanString(item.cr_submission_id)
      const matchedPost = posts.find(
        (p) =>
          (crRef && text(p.submission_ref) === crRef) ||
          text(p.submission_ref) === sid ||
          (p.account === item.account_id &&
            p.rejection_note &&
            (p.campaign_key === item.campaign_id || p.campaign === item.campaign_title))
      )
      const matchedCamp = campaigns.find(
        (c) => (item.campaign_id && (c.id === item.campaign_id || c.key === item.campaign_id))
      )
      const fb = changesBySub.get(sid)
      return cleanAppealItem(
        {
          ...item,
          clip_title: item.clip_title ?? matchedPost?.title ?? null,
          post_url: item.post_url ?? matchedPost?.url ?? null,
          campaign_title: item.campaign_title ?? matchedCamp?.title ?? matchedPost?.campaign ?? null,
          rejection_note: item.rejection_note ?? matchedPost?.rejection_note ?? null,
          feedback: fb?.detail
            ? { action: fb.action ?? '', detail: fb.detail, applied_at: fb.applied_at ?? '' }
            : null,
          remote_only: true
        },
        now
      )
    })
    .filter((x): x is AppealItem => x !== null)

  return {
    settings: {
      mode: cleanAppealMode(ap.mode),
      about: typeof ap.about === 'string' ? ap.about.trim() : ''
    },
    total: cleanNumber(ap.total) ?? items.length,
    total_sent: cleanNumber(ap.total_sent) ?? 0,
    sent_today: cleanNumber(ap.sent_today) ?? 0,
    max_per_day: cleanNumber(ap.max_per_day) ?? 1,
    counts: (ap.counts && typeof ap.counts === 'object' ? ap.counts : {}) as Record<string, number>,
    items,
    changes,
    source: 'remote'
  }
}

export function isWaitingForOwner(appeal: AppealItem): boolean {
  if (appeal.already_tried || appeal.deadline_passed) return false
  return appeal.state === 'ready' || appeal.state === 'needs_review'
}

export function appealClipLabel(appeal: AppealItem): string {
  if (appeal.clip_title) return appeal.clip_title
  if (appeal.campaign_title) return `${appeal.campaign_title} clip`
  return `Clip ${appeal.submission_id}`
}

export function appealStateDisplay(appeal: AppealItem): AppealStateDisplay {
  switch (appeal.state) {
    case 'pending_evidence':
      return { label: 'Being prepared', tone: 'dim', why: null }
    case 'ready':
    case 'needs_review':
      return { label: 'Waits for you', tone: 'warn', why: null }
    case 'sending':
      return { label: 'Sending', tone: 'info', why: null }
    case 'sent':
      return { label: 'Sent', tone: 'info', why: null }
    case 'send_uncertain':
      return { label: 'Tried to send (check status)', tone: 'warn', why: null }
    case 'won':
      return { label: 'Won', tone: 'ok', why: appeal.outcome_reason }
    case 'lost':
      return { label: 'Lost', tone: 'bad', why: appeal.outcome_reason }
    case 'do_not_appeal': {
      const why = appeal.reasons[0] || appeal.next_time || 'The clip broke a rule on the campaign page.'
      return { label: 'Not worth appealing', tone: 'bad', why }
    }
    case 'skipped':
      return { label: 'Not appealed', tone: 'dim', why: appeal.next_time || null }
    case 'expired':
      return { label: 'Deadline passed', tone: 'bad', why: null }
    default:
      return { label: appeal.state.replace(/_/g, ' '), tone: 'dim', why: null }
  }
}

export function appealVerdictWords(verdict: string | null): string | null {
  switch (verdict) {
    case 'strong': return 'Strong case for an appeal.'
    case 'rule_not_on_campaign_page': return 'Worth appealing. The rule was missing from the campaign page.'
    case 'weak': return 'Weak case for an appeal.'
    case 'do_not_appeal': return 'Do not appeal.'
    default: return null
  }
}

export function appealDaysLeftWords(appeal: AppealItem, now = Date.now()): string {
  if (!appeal.deadline_at && appeal.days_left === null) return 'Unknown'
  const days = appeal.days_left ?? computeDaysLeft(appeal.deadline_at, now).days
  const passed = appeal.deadline_passed || (days !== null && days <= 0)
  if (passed) return 'Deadline passed'
  if (days === null) return 'Unknown'
  if (days === 1) return 'Last day'
  return `${days} days left`
}

function stripEndPunctuation(s: string): string {
  return s.trim().replace(/[.?!;:,]+$/, '')
}

function shorten(s: string, max = 90): string {
  const clean = s.replace(/\s+/g, ' ').trim()
  if (clean.length <= max) return clean
  return `${clean.slice(0, max - 3).trimEnd()}...`
}

/**
 * Home "Needs you" line: one sentence naming which clip, why it was rejected, and what is missing.
 */
export function appealNeedsSentence(appeal: AppealItem): string {
  const clip = shorten(appealClipLabel(appeal), 55)
  const why = appeal.rejection_note
    ? `"${shorten(stripEndPunctuation(appeal.rejection_note), 75)}"`
    : appeal.category
      ? appeal.category.replace(/_/g, ' ')
      : 'an unspecified reason'

  let missingPart = ''
  if (appeal.missing.length > 0) {
    missingPart = stripEndPunctuation(shorten(appeal.missing[0], 90))
  } else if (appeal.risks.length > 0) {
    missingPart = stripEndPunctuation(shorten(appeal.risks[0], 90))
  } else if (appeal.verdict === 'rule_not_on_campaign_page') {
    missingPart = 'needs review: rule not listed on campaign page'
  } else if (appeal.verdict === 'weak') {
    missingPart = 'missing strong proof, so it waits for your decision'
  } else if (appeal.org_verified) {
    missingPart = 'needs your approval before appealing a verified brand'
  } else {
    missingPart = 'waiting for your approval to send'
  }

  const lowerFirst = missingPart.charAt(0).toLowerCase() + missingPart.slice(1)
  return `"${clip}" was rejected for ${why}; ${lowerFirst}.`
}

export function appealChangeText(appeal: AppealItem): string | null {
  if (appeal.feedback?.detail) return appeal.feedback.detail
  if (appeal.next_time) return appeal.next_time
  return null
}

export function fmtFileSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

export function appealFileLabel(file: AppealFile, index: number): string {
  if (file.kind === 'studio_pdf' || file.kind === 'pdf') return 'Studio PDF'
  if (file.kind === 'screen_recording' || file.kind === 'video') return 'Screen recording'
  if (file.kind === 'screenshot' || file.kind === 'picture') return `Screenshot ${index + 1}`
  return file.name
}

export function findAppealForPost(post: Post, items: AppealItem[]): AppealItem | null {
  if (!items.length) return null
  if (post.clipId) {
    const byClip = items.find((a) => a.clip_id === post.clipId)
    if (byClip) return byClip
  }
  if (post.url) {
    const byUrl = items.find((a) => a.post_url && a.post_url === post.url)
    if (byUrl) return byUrl
  }
  const byId = items.find(
    (a) =>
      a.submission_id === post.id ||
      a.cr_submission_id === post.id ||
      (a.post_id !== null && String(a.post_id) === post.id)
  )
  if (byId) return byId
  if (post.title && post.campaign) {
    const byTitle = items.find(
      (a) =>
        a.clip_title?.toLowerCase() === post.title?.toLowerCase() &&
        a.campaign_title?.toLowerCase() === post.campaign?.toLowerCase()
    )
    if (byTitle) return byTitle
  }
  return null
}
