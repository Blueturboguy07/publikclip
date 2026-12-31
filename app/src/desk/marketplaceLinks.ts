import type {
  BotMarketplaceSetting,
  MarketplaceConnection,
  MarketplaceLinkState,
  MarketplaceLinkedAccount
} from '../types'

export const MARKETPLACE_LINK_STATE_LABELS: Record<MarketplaceLinkState, string> = {
  linked: 'Linked',
  reconnect: 'Reconnect',
  not_linked: 'Not linked',
  unknown: 'Not checked yet'
}

export const MARKETPLACE_LINK_HELP: Record<string, string> = {
  clipster: 'In that window, open Profile, then click Connect.',
  vyro: 'In that window, open Settings, then click Connect Account.',
  clipping: 'Sign in with Discord in that window, then link your social accounts on CLIPPING.',
  tryshoot: 'In that window, open Connected Accounts and link your social accounts on Try Shoot.',
  contentrewards: 'In that window, click Connect next to your account.'
}

const SITE_LABELS: Record<string, string> = {
  clipster: 'Clipster',
  vyro: 'Vyro',
  clipping: 'CLIPPING',
  'clipping.net': 'CLIPPING',
  tryshoot: 'Try Shoot',
  shoot: 'Try Shoot',
  promotefun: 'Promote.fun',
  promote: 'Promote.fun',
  contentrewards: 'Content Rewards'
}

const STATE_RANK: Record<MarketplaceLinkState, number> = {
  reconnect: 0,
  not_linked: 1,
  unknown: 2,
  linked: 3
}

export function marketplaceSiteLabel(name: string): string {
  const key = String(name || '').trim().toLowerCase()
  return SITE_LABELS[key] ?? (key ? key.charAt(0).toUpperCase() + key.slice(1) : 'Platform')
}

export function formatAccountHandle(handle: string): string {
  const clean = String(handle || '').trim().replace(/^@+/, '')
  return clean ? `@${clean}` : '@'
}

export function partitionMarketplaceAccounts(accounts: MarketplaceLinkedAccount[] | undefined): {
  unlinked: MarketplaceLinkedAccount[]
  linked: MarketplaceLinkedAccount[]
} {
  const list = Array.isArray(accounts) ? accounts : []
  const sorted = [...list].sort((a, b) => (STATE_RANK[a.state] ?? 2) - (STATE_RANK[b.state] ?? 2))
  const unlinked: MarketplaceLinkedAccount[] = []
  const linked: MarketplaceLinkedAccount[] = []
  for (const acct of sorted) {
    if (acct.state === 'linked') linked.push(acct)
    else unlinked.push(acct)
  }
  return { unlinked, linked }
}

export interface UnlinkedHomeSummary {
  count: number
  sites: string[]
  title: string
  why: string
}

function joinList(items: string[]): string {
  if (items.length <= 1) return items[0] ?? ''
  if (items.length === 2) return `${items[0]} and ${items[1]}`
  return `${items.slice(0, -1).join(', ')} and ${items[items.length - 1]}`
}

/**
 * Compute the single Home "Needs you" line when at least one account on an enabled
 * (and signed-in, when connections are known) marketplace needs linking or reconnecting.
 */
export function summarizeUnlinkedMarketplaces(
  marketplaces: BotMarketplaceSetting[],
  connections?: MarketplaceConnection[],
  notPosting: ReadonlySet<string> = new Set()
): UnlinkedHomeSummary | null {
  const hasConnections = Array.isArray(connections) && connections.length > 0
  const ids = new Set<string>()
  const sites: string[] = []
  for (const m of marketplaces) {
    if (!m.new_clips) continue
    if (hasConnections) {
      const st = connections.find((c) => c.marketplace === m.name)?.status ?? 'not_connected'
      if (st !== 'connected' && st !== 'unverified') continue
    }
    const needing = (m.accounts ?? []).filter(
      (a) => (a.state === 'not_linked' || a.state === 'reconnect') && !notPosting.has(a.id)
    )
    if (needing.length > 0) {
      for (const a of needing) ids.add(a.id)
      sites.push(marketplaceSiteLabel(m.name))
    }
  }
  const count = ids.size
  if (count === 0) return null
  const siteText = joinList(sites)
  const title =
    count === 1
      ? `Link 1 account on ${siteText}`
      : `Link ${count} accounts on ${siteText}`
  return {
    count,
    sites,
    title,
    why: 'Clips from unlinked accounts cannot earn until linked.'
  }
}

export type LinkPreviewPreset = 'default' | 'all-linked' | 'two-unlinked' | 'reconnect'

export function readLinkPreviewPreset(): LinkPreviewPreset {
  try {
    const raw = new URLSearchParams(window.location.search).get('linkPreview')
    if (raw === 'all-linked' || raw === 'two-unlinked' || raw === 'reconnect') return raw
  } catch {
    // Non-browser environment
  }
  return 'default'
}

export function buildPreviewMarketplaces(preset: LinkPreviewPreset = readLinkPreviewPreset()): BotMarketplaceSetting[] {
  const checkedAt = '2026-12-28T10:15:00+00:00'
  if (preset === 'all-linked') {
    return [
      {
        name: 'clipster',
        new_clips: true,
        link_supported: true,
        accounts_checked_at: checkedAt,
        accounts: [
          { id: 'acc_yt_main', platform: 'youtube', handle: 'podcastclips_daily', state: 'linked' },
          { id: 'acc_ig_reels', platform: 'instagram', handle: 'founder_reels', state: 'linked' },
          { id: 'acc_tt_daily', platform: 'tiktok', handle: 'tt_daily', state: 'linked' }
        ]
      },
      {
        name: 'vyro',
        new_clips: true,
        link_supported: true,
        accounts_checked_at: checkedAt,
        accounts: [
          { id: 'acc_yt_main', platform: 'youtube', handle: 'podcastclips_daily', state: 'linked' },
          { id: 'acc_ig_reels', platform: 'instagram', handle: 'founder_reels', state: 'linked' }
        ]
      },
      {
        name: 'contentrewards',
        new_clips: false,
        link_supported: true,
        accounts_checked_at: null,
        accounts: [
          { id: 'acc_yt_main', platform: 'youtube', handle: 'podcastclips_daily', state: 'unknown' },
          { id: 'acc_ig_reels', platform: 'instagram', handle: 'founder_reels', state: 'unknown' }
        ]
      }
    ]
  }
  if (preset === 'two-unlinked') {
    return [
      {
        name: 'clipster',
        new_clips: true,
        link_supported: true,
        accounts_checked_at: checkedAt,
        accounts: [
          { id: 'acc_ig_reels', platform: 'instagram', handle: 'founder_reels', state: 'not_linked' },
          { id: 'acc_tt_daily', platform: 'tiktok', handle: 'tt_daily', state: 'not_linked' },
          { id: 'acc_yt_main', platform: 'youtube', handle: 'podcastclips_daily', state: 'linked' }
        ]
      },
      {
        name: 'vyro',
        new_clips: true,
        link_supported: true,
        accounts_checked_at: checkedAt,
        accounts: [
          { id: 'acc_yt_main', platform: 'youtube', handle: 'podcastclips_daily', state: 'linked' },
          { id: 'acc_ig_reels', platform: 'instagram', handle: 'founder_reels', state: 'linked' },
          { id: 'acc_tt_daily', platform: 'tiktok', handle: 'tt_daily', state: 'linked' }
        ]
      },
      {
        name: 'contentrewards',
        new_clips: true,
        link_supported: true,
        accounts_checked_at: null,
        accounts: [
          { id: 'acc_yt_main', platform: 'youtube', handle: 'podcastclips_daily', state: 'unknown' },
          { id: 'acc_ig_reels', platform: 'instagram', handle: 'founder_reels', state: 'unknown' }
        ]
      }
    ]
  }
  if (preset === 'reconnect') {
    return [
      {
        name: 'clipster',
        new_clips: true,
        link_supported: true,
        accounts_checked_at: checkedAt,
        accounts: [
          { id: 'acc_ig_reels', platform: 'instagram', handle: 'founder_reels', state: 'reconnect' },
          { id: 'acc_yt_main', platform: 'youtube', handle: 'podcastclips_daily', state: 'linked' },
          { id: 'acc_tt_daily', platform: 'tiktok', handle: 'tt_daily', state: 'linked' }
        ]
      },
      {
        name: 'vyro',
        new_clips: true,
        link_supported: true,
        accounts_checked_at: checkedAt,
        accounts: [
          { id: 'acc_tt_daily', platform: 'tiktok', handle: 'tt_daily', state: 'not_linked' },
          { id: 'acc_yt_main', platform: 'youtube', handle: 'podcastclips_daily', state: 'linked' }
        ]
      },
      {
        name: 'contentrewards',
        new_clips: false,
        link_supported: true,
        accounts_checked_at: null,
        accounts: [
          { id: 'acc_yt_main', platform: 'youtube', handle: 'podcastclips_daily', state: 'unknown' }
        ]
      }
    ]
  }
  // Default preview data: realistic mix matching mockAccounts
  return [
    {
      name: 'clipster',
      new_clips: true,
      link_supported: true,
      accounts_checked_at: checkedAt,
      accounts: [
        { id: 'acc_ig_reels', platform: 'instagram', handle: 'founder_reels', state: 'reconnect' },
        { id: 'acc_yt_main', platform: 'youtube', handle: 'podcastclips_daily', state: 'linked' }
      ]
    },
    {
      name: 'vyro',
      new_clips: true,
      link_supported: true,
      accounts_checked_at: checkedAt,
      accounts: [
        { id: 'acc_ig_reels', platform: 'instagram', handle: 'founder_reels', state: 'not_linked' },
        { id: 'acc_yt_main', platform: 'youtube', handle: 'podcastclips_daily', state: 'linked' }
      ]
    },
    {
      name: 'contentrewards',
      new_clips: false,
      link_supported: true,
      accounts_checked_at: null,
      accounts: [
        { id: 'acc_yt_main', platform: 'youtube', handle: 'podcastclips_daily', state: 'unknown' },
        { id: 'acc_ig_reels', platform: 'instagram', handle: 'founder_reels', state: 'unknown' }
      ]
    }
  ]
}
