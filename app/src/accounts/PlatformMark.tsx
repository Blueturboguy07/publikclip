import type { Platform } from './bridge'

/** TikTok is marked beta: nobody has tried it on the real site. */
export function BetaTag({ platform }: { platform: string }) {
  return platform === 'tiktok' ? (
    <small
      className="acc-beta"
      title="TikTok Beta: automated posting is experimental and may ask for extra login checks."
    >
      beta
    </small>
  ) : null
}

/** Distinct minimal marks for YouTube, Instagram, and TikTok (AU1). */

const LABELS: Record<string, string> = {
  youtube: 'YouTube',
  instagram: 'Instagram',
  tiktok: 'TikTok'
}

export function platformLabel(platform: string): string {
  return LABELS[platform] ?? platform
}

export function PlatformMark({ platform, size = 16 }: { platform: Platform | string; size?: number }) {
  if (platform === 'youtube') {
    return (
      <svg
        width={size}
        height={size}
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        className="acc-mark acc-mark-yt"
        aria-hidden="true"
      >
        <rect x="2.5" y="5.5" width="19" height="13" />
        <polygon points="10,9 15.5,12 10,15" fill="currentColor" stroke="none" />
      </svg>
    )
  }
  if (platform === 'instagram') {
    return (
      <svg
        width={size}
        height={size}
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        className="acc-mark acc-mark-ig"
        aria-hidden="true"
      >
        <rect x="3.5" y="3.5" width="17" height="17" />
        <circle cx="12" cy="12" r="4" />
        <circle cx="17" cy="7" r="1" fill="currentColor" stroke="none" />
      </svg>
    )
  }
  if (platform === 'tiktok') {
    return (
      <svg
        width={size}
        height={size}
        viewBox="0 0 24 24"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="square"
        strokeLinejoin="miter"
        className="acc-mark acc-mark-tt"
        aria-hidden="true"
      >
        <path d="M14 4v11.5a3.5 3.5 0 1 1-3.5-3.5h.5" />
        <path d="M14 4c1.2 2.4 3.2 4 6 4.2" />
      </svg>
    )
  }
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      className="acc-mark"
      aria-hidden="true"
    >
      <rect x="4" y="5" width="16" height="14" />
      <polygon points="10,9.5 14.5,12 10,14.5" fill="currentColor" stroke="none" />
    </svg>
  )
}
