import type { BusinessSocialKind, BusinessSource, BusinessSourceKind, DiscoveredProfile } from '../types'
import type { AccountState, LlmEngine, Platform } from './bridge'

export const SOCIAL_MAX_PRICE_TEXT = 'up to $0.06'
export const SOCIAL_PRICE_DETAIL = 'Publik API · up to $0.06 for up to 12 newest posts ($0.005 each, reused 7 days)'
export const CACHE_TTL_SEC = 7 * 24 * 60 * 60

export interface ClassifiedInput {
  kind: BusinessSourceKind | null
  isBareHandle: boolean
  label: string
  paid: boolean
}

export interface ConnectedAccountLike {
  platform: Platform
  handle: string
  knownHandle?: string | null
  state: AccountState | (string & {})
}

export interface OfferedProfile extends DiscoveredProfile {
  origin: 'connected' | 'website'
}

const UNKNOWN_HANDLES = new Set(['', 'unknown', 'none', 'n/a', 'na', 'null', '?'])
const SOCIAL_HANDLE_RE = /^[A-Za-z0-9._]+$/
const YOUTUBE_HANDLE_RE = /^[A-Za-z0-9._-]+$/
const YOUTUBE_CHANNEL_ID_RE = /^UC[A-Za-z0-9_-]{22}$/

function matchSocialHost(hostname: string): BusinessSocialKind | null {
  const h = hostname.toLowerCase().replace(/\.+$/, '')
  if (h === 'instagram.com' || h.endsWith('.instagram.com') || h === 'instagr.am' || h.endsWith('.instagr.am')) {
    return 'instagram'
  }
  if (h === 'tiktok.com' || h.endsWith('.tiktok.com')) {
    return 'tiktok'
  }
  if (h === 'youtube.com' || h.endsWith('.youtube.com') || h === 'youtu.be' || h.endsWith('.youtu.be')) {
    return 'youtube'
  }
  return null
}

/**
 * Pure client-side classification so the UI can show the bare @handle platform
 * switcher (BC1) and the exact price BEFORE the user clicks Read (BC5).
 */
export function classifyBusinessInput(
  raw: string,
  barePlatform: BusinessSocialKind = 'instagram'
): ClassifiedInput {
  const text = raw.trim()
  if (!text) {
    return { kind: null, isBareHandle: false, label: '', paid: false }
  }

  if (text.startsWith('@')) {
    const clean = text.replace(/^@+/, '')
    return {
      kind: barePlatform,
      isBareHandle: true,
      label: clean ? `@${clean}` : '@',
      paid: barePlatform === 'instagram' || barePlatform === 'tiktok'
    }
  }

  const lower = text.toLowerCase()
  const withScheme = lower.includes('://') ? text : text.includes('.') ? `https://${text}` : ''
  if (withScheme) {
    try {
      const u = new URL(withScheme)
      if (u.username || u.password) {
        return { kind: null, isBareHandle: false, label: '', paid: false }
      }
      const socialKind = matchSocialHost(u.hostname)
      if (socialKind === 'instagram') {
        return { kind: 'instagram', isBareHandle: false, label: 'Instagram profile', paid: true }
      }
      if (socialKind === 'tiktok') {
        return { kind: 'tiktok', isBareHandle: false, label: 'TikTok profile', paid: true }
      }
      if (socialKind === 'youtube') {
        return { kind: 'youtube', isBareHandle: false, label: 'YouTube channel', paid: false }
      }
      const host = u.hostname.toLowerCase().replace(/^www\./, '')
      return { kind: 'website', isBareHandle: false, label: host, paid: false }
    } catch {
      return { kind: null, isBareHandle: false, label: '', paid: false }
    }
  }

  return { kind: null, isBareHandle: false, label: '', paid: false }
}

/**
 * Turn one connected Instagram, TikTok, or YouTube account into a canonical
 * one-click profile offer (BC3). Returns null when the account is not connected
 * or does not have a known handle or channel link.
 */
export function connectedAccountToOffer(acc: ConnectedAccountLike): OfferedProfile | null {
  if (acc.state !== 'connected' && acc.state !== 'paused') return null
  const sourceHandle = acc.knownHandle !== undefined ? acc.knownHandle : acc.handle
  const raw = (sourceHandle ?? '').trim()
  const stripped = raw.replace(/^@+/, '').trim()
  if (!stripped || UNKNOWN_HANDLES.has(stripped.toLowerCase())) return null

  const looksLikeUrl = /^https?:\/\//i.test(raw) || raw.includes('youtube.com/') || raw.includes('instagram.com/') || raw.includes('tiktok.com/')
  if (looksLikeUrl) {
    try {
      const u = new URL(/^https?:\/\//i.test(raw) ? raw : `https://${raw}`)
      const socialKind = matchSocialHost(u.hostname)
      const segs = u.pathname.split('/').filter(Boolean)
      if (acc.platform === 'instagram' && socialKind === 'instagram' && segs.length > 0) {
        const h = segs[0].replace(/^@+/, '').toLowerCase()
        if (SOCIAL_HANDLE_RE.test(h)) {
          return {
            id: `instagram:${h}`,
            kind: 'instagram',
            handle: h,
            url: `https://www.instagram.com/${h}/`,
            origin: 'connected'
          }
        }
      }
      if (acc.platform === 'tiktok' && socialKind === 'tiktok' && segs.length > 0) {
        const h = segs[0].replace(/^@+/, '').toLowerCase()
        if (SOCIAL_HANDLE_RE.test(h)) {
          return {
            id: `tiktok:${h}`,
            kind: 'tiktok',
            handle: h,
            url: `https://www.tiktok.com/@${h}`,
            origin: 'connected'
          }
        }
      }
      if (acc.platform === 'youtube' && socialKind === 'youtube' && segs.length > 0) {
        const first = segs[0]
        if (first.startsWith('@')) {
          const h = first.slice(1).toLowerCase()
          if (YOUTUBE_HANDLE_RE.test(h)) {
            return {
              id: `youtube:${h}`,
              kind: 'youtube',
              handle: h,
              url: `https://www.youtube.com/@${h}`,
              origin: 'connected'
            }
          }
        }
        if (first.toLowerCase() === 'channel' && segs.length > 1 && YOUTUBE_CHANNEL_ID_RE.test(segs[1])) {
          return {
            id: `youtube:channel:${segs[1]}`,
            kind: 'youtube',
            handle: segs[1],
            url: `https://www.youtube.com/channel/${segs[1]}`,
            origin: 'connected'
          }
        }
        if ((first.toLowerCase() === 'c' || first.toLowerCase() === 'user') && segs.length > 1) {
          const slug = segs[1].toLowerCase()
          if (YOUTUBE_HANDLE_RE.test(slug)) {
            return {
              id: `youtube:${slug}`,
              kind: 'youtube',
              handle: slug,
              url: `https://www.youtube.com/${first.toLowerCase()}/${segs[1]}`,
              origin: 'connected'
            }
          }
        }
      }
    } catch {
      return null
    }
    return null
  }

  if (acc.platform === 'instagram') {
    const h = stripped.toLowerCase()
    if (!SOCIAL_HANDLE_RE.test(h)) return null
    return {
      id: `instagram:${h}`,
      kind: 'instagram',
      handle: h,
      url: `https://www.instagram.com/${h}/`,
      origin: 'connected'
    }
  }

  if (acc.platform === 'tiktok') {
    const h = stripped.toLowerCase()
    if (!SOCIAL_HANDLE_RE.test(h)) return null
    return {
      id: `tiktok:${h}`,
      kind: 'tiktok',
      handle: h,
      url: `https://www.tiktok.com/@${h}`,
      origin: 'connected'
    }
  }

  if (acc.platform === 'youtube') {
    if (YOUTUBE_CHANNEL_ID_RE.test(stripped)) {
      return {
        id: `youtube:channel:${stripped}`,
        kind: 'youtube',
        handle: stripped,
        url: `https://www.youtube.com/channel/${stripped}`,
        origin: 'connected'
      }
    }
    if (!YOUTUBE_HANDLE_RE.test(stripped)) return null
    const h = stripped.toLowerCase()
    return {
      id: `youtube:${h}`,
      kind: 'youtube',
      handle: h,
      url: `https://www.youtube.com/@${h}`,
      origin: 'connected'
    }
  }

  return null
}

/**
 * Merge connected accounts and website-discovered profiles into one deduplicated
 * list of one-click offers (BC3). Skips anything already saved.
 */
export function mergeOfferedProfiles(
  connectedAccounts: readonly ConnectedAccountLike[],
  savedSources: readonly BusinessSource[]
): OfferedProfile[] {
  const savedIds = new Set(savedSources.map((s) => s.id.toLowerCase()))
  const seen = new Set<string>()
  const out: OfferedProfile[] = []

  for (const acc of connectedAccounts) {
    const offer = connectedAccountToOffer(acc)
    if (!offer) continue
    const key = offer.id.toLowerCase()
    if (savedIds.has(key) || seen.has(key)) continue
    seen.add(key)
    out.push(offer)
  }

  for (const src of savedSources) {
    if (src.kind !== 'website' || !Array.isArray(src.discovered)) continue
    for (const d of src.discovered) {
      if (!d.id) continue
      const key = d.id.toLowerCase()
      if (savedIds.has(key) || seen.has(key)) continue
      seen.add(key)
      out.push({ ...d, origin: 'website' })
    }
  }

  return out
}

export function priceLineBeforeClick(
  classified: ClassifiedInput,
  llm: LlmEngine
): { text: string; blockedByEngine: boolean } {
  const isPublik = llm === 'publik'

  if (!classified.kind) {
    if (isPublik) {
      return {
        text: 'Instagram and TikTok profiles cost a few cents.',
        blockedByEngine: false
      }
    }
    return {
      text: 'Website & YouTube: free. IG/TikTok needs Publik API.',
      blockedByEngine: false
    }
  }

  if (!classified.paid) {
    return {
      text: 'Free · reads public page (no login)',
      blockedByEngine: false
    }
  }

  if (!isPublik) {
    return {
      text: 'Reading posts needs Publik API',
      blockedByEngine: true
    }
  }

  return {
    text: SOCIAL_PRICE_DETAIL,
    blockedByEngine: false
  }
}

export function kindLabel(kind: BusinessSourceKind): string {
  if (kind === 'instagram') return 'Instagram'
  if (kind === 'tiktok') return 'TikTok'
  if (kind === 'youtube') return 'YouTube'
  return 'Website'
}

export function isPaidKind(kind: BusinessSourceKind): boolean {
  return kind === 'instagram' || kind === 'tiktok'
}

export function isFreshWithinCache(source: BusinessSource, nowSec: number = Date.now() / 1000): boolean {
  if (!source.fetched_at) return false
  const age = nowSec - source.fetched_at
  return age >= 0 && age < CACHE_TTL_SEC
}

/** BC7: Missing numbers stay missing, never 0. */
export function formatRealViews(views: number | null | undefined): string | null {
  if (typeof views !== 'number' || !Number.isFinite(views) || views <= 0) return null
  return `${Math.round(views).toLocaleString()} views`
}

export function formatPostsRead(count: number | null | undefined): string | null {
  if (typeof count !== 'number' || !Number.isFinite(count) || count <= 0) return null
  return count === 1 ? '1 post read' : `${Math.round(count)} posts read`
}

export function trimCaption(text: string, max = 96): string {
  const clean = text.replace(/\s+/g, ' ').trim()
  if (clean.length <= max) return clean
  const cut = clean.slice(0, max - 1).trimEnd()
  return `${cut}...`
}

export function buildSourceFactsLine(src: BusinessSource): string {
  const postsText = formatPostsRead(src.posts_count)
  const bestViews = formatRealViews(src.best_post?.views)
  const bestCaption = src.best_post?.caption ? trimCaption(src.best_post.caption, 88) : ''

  if (src.kind === 'website') {
    return (src.summary || '').trim()
  }

  const parts: string[] = []
  if (postsText) parts.push(postsText)
  if (bestCaption && bestViews) {
    parts.push(`Best: "${bestCaption}"`)
    parts.push(bestViews)
  }
  if (parts.length > 0) return parts.join(' · ')
  return (src.summary || '').trim()
}
