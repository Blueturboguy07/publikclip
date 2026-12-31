// Payouts model, single verified facts table, and formatting rules (UX500 to UX507, PO1 to PO8).
import type { MarketplaceConnection, MarketplaceEarningsResult, PayoutRow } from '../types'
import { fmtDay, fmtUsd } from './model'

export const PAYOUT_SITE_ORDER = ['clipster', 'vyro', 'promotefun', 'tryshoot', 'clipping', 'contentrewards'] as const
export type PayoutSite = (typeof PAYOUT_SITE_ORDER)[number]

export interface PayoutSiteSpec {
  marketplace: PayoutSite
  label: string
  url: string
  history_url: string | null
  settings_url: string | null
  min_payout_usd: number | null
  cadence_note: string | null
  fee_note: string | null
  setup_note: string | null
  timing_note: string | null
  button_label: string | null
  checked_on: string | null
  url_confirmed: boolean
  min_confirmed: boolean
  button_confirmed: boolean
  sync_supported: boolean
  sync_reason: string | null
  bot_browser_allowed: boolean
}

/**
 * Single frontend table of verified payout rules mirroring autoclip/src/autoclip/payout_pages.py.
 * Promote.fun and Try Shoot are not read yet and never invent a minimum or fee.
 */
export const PAYOUT_SITE_SPECS: Record<PayoutSite, PayoutSiteSpec> = {
  clipster: {
    marketplace: 'clipster',
    label: 'Clipster',
    url: 'https://www.clipster.com/earnings',
    history_url: null,
    settings_url: null,
    min_payout_usd: 50,
    cadence_note: null,
    fee_note: '5% fee',
    setup_note:
      'No setup in advance; enter payout details at each withdrawal. PayPal, Visa prepaid card, or Amazon gift card (each up to $2,000), USDT (ERC20), or bank transfer for Europe, UK, India, Indonesia, Nepal, Pakistan, and Philippines (not US banks).',
    timing_note: 'Money arrives about 2 days after a campaign ends and is reviewed. Withdraw appears only with a balance.',
    button_label: 'Withdraw',
    checked_on: '2026-12-28',
    url_confirmed: true,
    min_confirmed: true,
    button_confirmed: true,
    sync_supported: true,
    sync_reason: null,
    bot_browser_allowed: true
  },
  vyro: {
    marketplace: 'vyro',
    label: 'Vyro',
    url: 'https://app.vyro.com/earnings',
    history_url: null,
    settings_url: 'https://app.vyro.com/settings',
    min_payout_usd: 10,
    cadence_note: 'Once every 7 days',
    fee_note: 'No Vyro fee listed',
    setup_note:
      'Once: click Add account on Earnings (or Connect a Whop account in Settings) to create a new Whop account with your Vyro email (existing Whop accounts cannot be linked), then finish identity check and add a bank or wallet inside Whop.',
    timing_note: 'Pending money usually becomes available 7 to 10 days after the campaign ends.',
    button_label: 'Cash Out',
    checked_on: '2026-12-28',
    url_confirmed: true,
    min_confirmed: true,
    button_confirmed: true,
    sync_supported: true,
    sync_reason: null,
    bot_browser_allowed: true
  },
  clipping: {
    marketplace: 'clipping',
    label: 'CLIPPING',
    url: 'https://clipping.net/c/discover',
    history_url: null,
    settings_url: null,
    min_payout_usd: 0,
    cadence_note: 'Cycle-based; sent automatically on approval',
    fee_note: 'Payment processor fees may apply',
    setup_note:
      'Sign in with Discord in your normal browser (CLIPPING terms section 4 forbid automated tools or browsers). One clipper account only; multiple social accounts allowed. Save the campaign payout method (PayPal, USDT on Ethereum, or USDC on Ethereum) before submitting. No dollar minimum; a clip counts from 1,000 views and each campaign sets its own total view minimum.',
    timing_note:
      'Paid automatically in batches after the sponsor closes the cycle, runs an anti-bot review, and approves payouts.',
    button_label: null,
    checked_on: '2026-12-29',
    url_confirmed: false,
    min_confirmed: true,
    button_confirmed: false,
    sync_supported: false,
    sync_reason: 'Sync is off for CLIPPING because its terms (section 4) forbid automated tools. Open CLIPPING in your normal browser to check payouts.',
    bot_browser_allowed: false
  },
  tryshoot: {
    marketplace: 'tryshoot',
    label: 'Try Shoot',
    url: 'https://tryshoot.com/payouts',
    history_url: null,
    settings_url: null,
    min_payout_usd: 10,
    cadence_note: null,
    fee_note: '7% Shoot fee plus payout provider fee',
    setup_note:
      'Google sign-in works, then set username and birthday. ID check (government ID and face match via Didit, 18+) required before first withdrawal. Payouts via Wise bank transfer or USDT (Ethereum). Email code confirmation on every withdrawal.',
    timing_note:
      'Approved clips clear through a 10-day pending hold before becoming ready to withdraw. Hand in the ready-to-paste post link within 30 minutes of posting.',
    button_label: null,
    checked_on: '2026-12-29',
    url_confirmed: false,
    min_confirmed: true,
    button_confirmed: false,
    sync_supported: false,
    sync_reason: 'Sync is off for Try Shoot because its terms ban scraping, bypassing rate limits, and evading submission limits. Open Try Shoot to check payouts.',
    bot_browser_allowed: true
  },
  promotefun: {
    marketplace: 'promotefun',
    label: 'Promote.fun',
    url: 'https://www.promote.fun/payouts',
    history_url: null,
    settings_url: null,
    min_payout_usd: null,
    cadence_note: null,
    fee_note: null,
    setup_note: null,
    timing_note: null,
    button_label: null,
    checked_on: null,
    url_confirmed: false,
    min_confirmed: false,
    button_confirmed: false,
    sync_supported: false,
    sync_reason: 'Sync is off for Promote.fun. Open Promote.fun to check payouts.',
    bot_browser_allowed: true
  },
  contentrewards: {
    marketplace: 'contentrewards',
    label: 'Content Rewards',
    url: 'https://contentrewards.com/c/finance',
    history_url: 'https://contentrewards.com/c/earnings',
    settings_url: null,
    min_payout_usd: 10,
    cadence_note: null,
    fee_note: '10% creator fee already taken before balance; withdrawal fee depends on method',
    setup_note:
      'Once: verify identity (click Continue) and add a bank account; both ask for a code by email. Earnings reach your balance by themselves; click Withdraw to cash out.',
    timing_note: 'Earnings move to your balance automatically; history is at /c/earnings.',
    button_label: 'Withdraw',
    checked_on: '2026-12-28',
    url_confirmed: true,
    min_confirmed: true,
    button_confirmed: true,
    sync_supported: true,
    sync_reason: null,
    bot_browser_allowed: true
  }
}

export const PAYOUT_SITE_LABELS: Record<PayoutSite, string> = {
  clipster: 'Clipster',
  vyro: 'Vyro',
  clipping: 'CLIPPING',
  tryshoot: 'Try Shoot',
  promotefun: 'Promote.fun',
  contentrewards: 'Content Rewards'
}

const SITE_ALIASES: Record<string, PayoutSite> = {
  clipster: 'clipster',
  vyro: 'vyro',
  clipping: 'clipping',
  'clipping.net': 'clipping',
  clippingnet: 'clipping',
  clipping_net: 'clipping',
  'clipping-net': 'clipping',
  promotefun: 'promotefun',
  promote: 'promotefun',
  promote_fun: 'promotefun',
  'promote-fun': 'promotefun',
  'promote.fun': 'promotefun',
  tryshoot: 'tryshoot',
  shoot: 'tryshoot',
  'tryshoot.com': 'tryshoot',
  try_shoot: 'tryshoot',
  'try-shoot': 'tryshoot',
  contentrewards: 'contentrewards',
  content_rewards: 'contentrewards',
  'content-rewards': 'contentrewards',
  cr: 'contentrewards'
}

export function canonicalPayoutSite(name: string): PayoutSite | null {
  const key = String(name || '').trim().toLowerCase()
  return Object.hasOwn(SITE_ALIASES, key) ? SITE_ALIASES[key] : null
}

export function payoutSiteLabel(name: string): string {
  const canon = canonicalPayoutSite(name)
  if (canon) return PAYOUT_SITE_LABELS[canon]
  const clean = String(name || '').trim()
  return clean ? clean.charAt(0).toUpperCase() + clean.slice(1) : 'Platform'
}

/** UX501 / PO5: Unread amounts show "Not read yet", never $0. */
export function fmtPayoutAmount(value: number | null | undefined, read: boolean): string {
  if (!read || value === null || value === undefined || !Number.isFinite(value)) return 'Not read yet'
  return fmtUsd(value)
}

/** UX507 / PO8: Below-minimum shortfall text, e.g. "$1.17 of $10.00 ($8.83 short)". */
export function fmtShortfall(ready: number, min: number): string {
  const missing = Math.max(0, Math.round((min - ready) * 100) / 100)
  return `${fmtUsd(ready)} of ${fmtUsd(min)} (${fmtUsd(missing)} short)`
}

/** Compact one-line summary of confirmed rules only; returns null when site rules are unread. */
export function fmtPayoutFactsLine(
  row: Pick<PayoutRow, 'min_payout_usd' | 'cadence_note' | 'fee_note' | 'button_label'>
): string | null {
  const parts: string[] = []
  if (typeof row.min_payout_usd === 'number' && Number.isFinite(row.min_payout_usd)) {
    parts.push(row.min_payout_usd === 0 ? 'No dollar minimum' : `Min ${fmtUsd(row.min_payout_usd)}`)
  }
  if (row.cadence_note) parts.push(row.cadence_note)
  if (row.fee_note) parts.push(row.fee_note)
  if (row.button_label) parts.push(`Site button: "${row.button_label}"`)
  return parts.length > 0 ? parts.join(' · ') : null
}

/** Short plain-English waiting note: what it is waiting for and the date if known. */
export function fmtWaitingDetail(row: Pick<PayoutRow, 'waiting_usd' | 'waiting_reason' | 'waiting_until' | 'read'>): string | null {
  if (!row.read) return null
  const amount = row.waiting_usd ?? 0
  const datePart = (() => {
    if (!row.waiting_until) return null
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(row.waiting_until.trim())
    if (m) {
      const dt = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]))
      return dt.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
    }
    return fmtDay(row.waiting_until)
  })()
  const reasonLabel =
    row.waiting_reason === 'review'
      ? 'For review'
      : row.waiting_reason === 'minimum'
        ? 'For minimum'
        : row.waiting_reason === 'campaign_end'
          ? 'For campaign end'
          : amount > 0
            ? 'Pending payout'
            : null
  if (!reasonLabel && !datePart) return null
  if (reasonLabel && datePart) return `${reasonLabel} · ${datePart}`
  return reasonLabel ?? datePart
}

/** PO3 / UX502: Claim is primary iff confirmed ready balance > 0, meets minimum, and has no blocker. */
export function isPayoutClaimable(
  row: Pick<PayoutRow, 'ready_to_claim_usd' | 'min_payout_usd' | 'requirement' | 'read'>
): boolean {
  if (!row.read) return false
  const ready = row.ready_to_claim_usd
  if (ready === null || ready === undefined || !Number.isFinite(ready) || ready <= 0) return false
  if (row.min_payout_usd !== null && row.min_payout_usd !== undefined && Number.isFinite(row.min_payout_usd) && ready < row.min_payout_usd) {
    return false
  }
  if (row.requirement && row.requirement.trim().length > 0) return false
  return true
}

function siteOrderIndex(site: string): number {
  const canon = canonicalPayoutSite(site)
  if (!canon) return PAYOUT_SITE_ORDER.length
  return PAYOUT_SITE_ORDER.indexOf(canon)
}

function sortPayoutRows(rows: PayoutRow[]): PayoutRow[] {
  return [...rows].sort((a, b) => {
    if (a.can_claim !== b.can_claim) return a.can_claim ? -1 : 1
    const ra = a.ready_to_claim_usd ?? -1
    const rb = b.ready_to_claim_usd ?? -1
    if (ra !== rb) return rb - ra
    const wa = a.waiting_usd ?? -1
    const wb = b.waiting_usd ?? -1
    if (wa !== wb) return wb - wa
    const pa = a.paid_out_usd ?? -1
    const pb = b.paid_out_usd ?? -1
    if (pa !== pb) return pb - pa
    return siteOrderIndex(a.marketplace) - siteOrderIndex(b.marketplace)
  })
}

function normalizeRow(row: PayoutRow): PayoutRow {
  const canon = canonicalPayoutSite(row.marketplace)
  const spec = canon ? PAYOUT_SITE_SPECS[canon] : null
  const read = Boolean(row.read || row.last_synced_at)
  const ready = read && typeof row.ready_to_claim_usd === 'number' && Number.isFinite(row.ready_to_claim_usd)
    ? Math.max(0, row.ready_to_claim_usd)
    : null
  const waiting = read && typeof row.waiting_usd === 'number' && Number.isFinite(row.waiting_usd)
    ? Math.max(0, row.waiting_usd)
    : null
  const paid = read && typeof row.paid_out_usd === 'number' && Number.isFinite(row.paid_out_usd)
    ? Math.max(0, row.paid_out_usd)
    : null
  const minPayout =
    typeof row.min_payout_usd === 'number' && Number.isFinite(row.min_payout_usd)
      ? row.min_payout_usd
      : (spec?.min_payout_usd ?? null)

  const belowMin = read && ready !== null && minPayout !== null && minPayout > 0 && ready < minPayout
  const eligible = read && ready !== null && ready > 0 && (minPayout === null || ready >= minPayout)
  const shortfallUsd = belowMin && ready !== null && minPayout !== null
    ? Math.round((minPayout - ready) * 100) / 100
    : null

  // PO8: Below minimum shows exact shortfall; never push an identity check when person cannot withdraw yet.
  let requirement: string | null = null
  if (belowMin && ready !== null && minPayout !== null) {
    requirement = fmtShortfall(ready, minPayout)
  } else if (eligible && row.requirement && row.requirement.trim()) {
    requirement = row.requirement.trim()
  }

  const normalized: PayoutRow = {
    ...row,
    marketplace: canon ?? row.marketplace,
    label: row.label || (spec?.label ?? payoutSiteLabel(row.marketplace)),
    payout_url: row.payout_url || (spec?.url ?? ''),
    history_url: row.history_url ?? spec?.history_url ?? null,
    settings_url: row.settings_url ?? spec?.settings_url ?? null,
    checked_on: row.checked_on ?? spec?.checked_on ?? null,
    cadence_note: row.cadence_note ?? spec?.cadence_note ?? null,
    fee_note: row.fee_note ?? spec?.fee_note ?? null,
    setup_note: row.setup_note ?? spec?.setup_note ?? null,
    timing_note: row.timing_note ?? spec?.timing_note ?? null,
    button_label: row.button_label ?? spec?.button_label ?? null,
    url_confirmed: row.url_confirmed ?? spec?.url_confirmed ?? false,
    min_confirmed: row.min_confirmed ?? spec?.min_confirmed ?? false,
    button_confirmed: row.button_confirmed ?? spec?.button_confirmed ?? false,
    sync_supported: row.sync_supported ?? spec?.sync_supported ?? false,
    sync_reason: row.sync_reason ?? spec?.sync_reason ?? null,
    bot_browser_allowed: row.bot_browser_allowed ?? spec?.bot_browser_allowed ?? true,
    read,
    ready_to_claim_usd: ready,
    shortfall_usd: shortfallUsd,
    waiting_usd: waiting,
    paid_out_usd: paid,
    min_payout_usd: minPayout,
    requirement,
    can_claim: false
  }
  normalized.can_claim = isPayoutClaimable(normalized)
  const hasMoney = (ready ?? 0) > 0 || (waiting ?? 0) > 0 || (paid ?? 0) > 0
  normalized.visible = Boolean(row.visible || row.has_signin || hasMoney)
  return normalized
}

/**
 * Derive the visible, sorted payout rows from bot `earnings.payouts`, falling back
 * cleanly to `desk.payouts` or legacy `earnings.by_marketplace` + `connections`.
 * Never treats unread amounts as $0, never invents minimums/fees, and never treats estimates as claimable.
 */
export function buildVisiblePayouts(
  earnings: MarketplaceEarningsResult | null | undefined,
  connections: MarketplaceConnection[] = [],
  deskSites: PayoutRow[] | null | undefined = null
): PayoutRow[] {
  if (Array.isArray(earnings?.payouts) && earnings.payouts.length > 0) {
    return sortPayoutRows(earnings.payouts.map(normalizeRow).filter((r) => r.visible))
  }
  if (Array.isArray(deskSites) && deskSites.length > 0) {
    return sortPayoutRows(deskSites.map(normalizeRow).filter((r) => r.visible))
  }

  const connMap = new Map<string, string>()
  for (const c of connections) {
    const canon = canonicalPayoutSite(c.marketplace)
    if (canon) connMap.set(canon, c.status)
  }

  const buckets = earnings?.by_marketplace ?? {}
  const derived: PayoutRow[] = []
  for (const site of PAYOUT_SITE_ORDER) {
    const spec = PAYOUT_SITE_SPECS[site]
    const b = buckets[site]
    const status = connMap.get(site) ?? 'not_connected'
    const hasSignin = status === 'connected' || status === 'unverified' || status === 'self_reported'
    const read = Boolean(b?.last_synced_at)
    const ready = read && typeof b?.wallet_balance_usd === 'number' && Number.isFinite(b.wallet_balance_usd)
      ? Math.max(0, b.wallet_balance_usd)
      : null
    const paid = read && typeof b?.paid_usd === 'number' && Number.isFinite(b.paid_usd) ? Math.max(0, b.paid_usd) : null
    const accruedNet = read && typeof b?.accrued_net_usd === 'number' && Number.isFinite(b.accrued_net_usd) ? b.accrued_net_usd : 0
    const waiting = read ? Math.max(0, Math.round((accruedNet - (paid ?? 0) - (ready ?? 0)) * 100) / 100) : null
    const pendingCount = b?.pending ?? 0
    const waitingReason = pendingCount > 0 ? 'review' : (waiting ?? 0) > 0 ? 'review' : null
    const hasMoney = (ready ?? 0) > 0 || (waiting ?? 0) > 0 || (paid ?? 0) > 0 || (b?.total ?? 0) > 0
    if (!hasSignin && !hasMoney) continue
    derived.push(
      normalizeRow({
        marketplace: site,
        label: spec.label,
        payout_url: spec.url,
        history_url: spec.history_url,
        settings_url: spec.settings_url,
        checked_on: spec.checked_on,
        cadence_note: spec.cadence_note,
        fee_note: spec.fee_note,
        setup_note: spec.setup_note,
        timing_note: spec.timing_note,
        button_label: spec.button_label,
        url_confirmed: spec.url_confirmed,
        min_confirmed: spec.min_confirmed,
        button_confirmed: spec.button_confirmed,
        sync_supported: spec.sync_supported,
        sync_reason: spec.sync_reason,
        bot_browser_allowed: spec.bot_browser_allowed,
        has_signin: hasSignin,
        connection_status: status,
        new_clips_enabled: site !== 'contentrewards' && site !== 'promotefun' && site !== 'tryshoot' && site !== 'clipping',
        read,
        last_synced_at: b?.last_synced_at ?? null,
        ready_to_claim_usd: ready,
        shortfall_usd: null,
        waiting_usd: waiting,
        waiting_reason: waitingReason,
        waiting_until: null,
        paid_out_usd: paid,
        min_payout_usd: spec.min_payout_usd,
        requirement: null,
        can_claim: false,
        visible: true
      })
    )
  }
  return sortPayoutRows(derived)
}

/** Sum of ready-to-claim USD across claimable rows. Returns null if no site has been read. */
export function totalClaimableUsd(rows: PayoutRow[]): number | null {
  if (!rows.some((r) => r.read)) return null
  const sum = rows.reduce((acc, r) => (r.can_claim && r.ready_to_claim_usd !== null ? acc + r.ready_to_claim_usd : acc), 0)
  return Math.round(sum * 100) / 100
}
