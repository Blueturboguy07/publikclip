import { useEffect, useRef, useState } from 'react'
import { openAiChat } from '../aiChat/open'
import type { ButtonHTMLAttributes, ReactNode } from 'react'
import { clipDate, clipName, fmtAge, fmtCount, fmtDay, fmtGuess, fmtRate, fmtUsd, isSettled, isShort, plural, STATE_WORDS, whenOf } from './model'
import type { Post } from './model'
import { openLink } from './source'
import type { DeskFeed } from './useDesk'
import { BotState } from '../accounts/BotState'
import { ConnectDialog } from '../accounts/ConnectDialog'
import { useBotApp } from '../accounts/useBotApp'
import {
  dismissAppUpdate,
  openSettings,
  useAppUpdate
} from '../components/settingsStore'
import type { SettingsTab } from '../components/settingsStore'
import './desk.css'
import '../components/ux-a.css'

export { openSettings }
export type { SettingsTab }

/** Parts shared by Home, Clips, Campaigns and Research. */

const ICONS = {
  home: 'M4 11l8-7 8 7M6 9.5V20h12V9.5M10 20v-6h4v6',
  eye: 'M2 12s3.5-6 10-6 10 6 10 6-3.5 6-10 6-10-6-10-6zM12 9a3 3 0 1 0 .01 0',
  clips: 'M4 5h16v14H4zM8 5v14M16 5v14M4 9.7h4M4 14.3h4M16 9.7h4M16 14.3h4',
  cut: 'M6 6a3 3 0 1 0 .01 0M6 18a3 3 0 1 0 .01 0M8.5 8l11 9M8.5 16l11-9',
  target: 'M12 3v4M12 17v4M3 12h4M17 12h4M12 7a5 5 0 1 0 .01 0',
  research: 'M10 4a6 6 0 1 0 .01 0M14.5 14.5L20 20',
  refresh: 'M20 12a8 8 0 1 1-2.5-5.8M20 4v5h-5',
  open: 'M14 4h6v6M20 4l-9 9M18 14v6H4V6h6',
  close: 'M5 5l14 14M19 5L5 19',
  check: 'M4 12l5 5L20 6',
  link: 'M10 14a4 4 0 0 0 6 .4l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-6-.4l-3 3a4 4 0 0 0 5.7 5.7l1-1',
  plug: 'M9 3v5M15 3v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v4',
  edit: 'M4 20l1-5L16 4l4 4L9 19z',
  send: 'M21 3L3 10l7 3 3 7zM21 3L10 13',
  undo: 'M9 7L4 12l5 5M4 12h10a5 5 0 0 1 0 8',
  copy: 'M9 9h10v11H9zM5 15V4h10',
  youtube: 'M3 6h18v12H3zM10 9.5v5l4.5-2.5z',
  instagram: 'M4 4h16v16H4zM12 8a4 4 0 1 0 .01 0M16.8 7.2h.01',
  tiktok: 'M14 4v11.5a3.5 3.5 0 1 1-3.5-3.5h.5M14 4c1.2 2.4 3.2 4 6 4.2',
  video: 'M4 5h16v14H4zM10 9.5v5l4.5-2.5z',
  alert: 'M12 3l9 17H3zM12 9v5M12 17h.01',
  appeal: 'M12 3l7 4v5c0 5-3.5 8-7 9-3.5-1-7-4-7-9V7l7-4zM12 8v4M12 16h.01',
  play: 'M7 5l12 7-12 7z',
  pause: 'M7 5h3.5v14H7zM13.5 5H17v14h-3.5z',
  stop: 'M6 6h12v12H6z',
  plus: 'M12 5v14M5 12h14',
  folder: 'M3 7h7l2 2h9v10H3z',
  key: 'M8 14a4 4 0 1 1 3.5-2h9.5v3h-3v2h-3v-2h-3.5A4 4 0 0 1 8 14z',
  trash: 'M4 7h16M9 7V4h6v3M7 7l1 13h8l1-13',
  sliders: 'M4 7h16M4 17h16M9 4v6M15 14v6',
  globe: 'M12 3a9 9 0 1 0 .01 0M3 12h18M12 3a13 13 0 0 1 0 18M12 3a13 13 0 0 0 0 18',
  arrowLeft: 'M19 12H5M11 6l-6 6 6 6',
  arrowRight: 'M5 12h14M13 6l6 6-6 6',
  chart: 'M4 19h16M7 15v-4M12 15V7M17 15v-6',
  sparkles: 'M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z',
  download: 'M12 4v11M7 11l5 5 5-5M4 20h16',
  dollar: 'M12 3v18M16 7.5c0-1.7-1.8-2.5-4-2.5s-4 .9-4 2.5 1.5 2.4 4 3 4 1.3 4 3-1.8 2.5-4 2.5-4-.9-4-2.5',
  more: 'M5 12h.01M12 12h.01M19 12h.01',
  settings: 'M12 9a3 3 0 1 0 .01 0M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z'
} as const
export type IconName = keyof typeof ICONS

export function Icon({ name }: { name: IconName }) {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
      <path d={ICONS[name]} />
    </svg>
  )
}

export const platformIcon = (p: string): IconName => {
  if (p === 'shorts') return 'youtube'
  if (p === 'reels') return 'instagram'
  return p === 'youtube' || p === 'instagram' || p === 'tiktok' ? p : 'video'
}
const PLATFORM_WORDS: Record<string, string> = {
  youtube: 'YouTube',
  shorts: 'YouTube',
  reels: 'Instagram',
  instagram: 'Instagram',
  tiktok: 'TikTok',
  x: 'X',
  facebook: 'Facebook'
}
export const platformName = (p: string) => PLATFORM_WORDS[p] ?? (p || 'Unknown')

interface BtnProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  icon: IconName
  main?: boolean
  ghost?: boolean
  danger?: boolean
}

/** Every button has a sign. Without children it needs an aria-label. */
export function Btn({ icon, main, ghost, danger, children, className, ...rest }: BtnProps) {
  const tier = main ? ' dk-btn-main' : danger ? ' dk-btn-danger' : ghost ? ' dk-btn-ghost' : ''
  return (
    <button
      type="button"
      title={children ? rest.title : (rest.title ?? rest['aria-label'])}
      {...rest}
      className={`dk-btn${tier}${children ? '' : ' dk-btn-icon'}${className ? ` ${className}` : ''}`}
    >
      <Icon name={icon} />
      {children}
    </button>
  )
}

export function Thumb({ src, fallbacks = [], platform, portrait = false, eager = false, placeholder }: {
  src: string | null
  fallbacks?: string[]
  platform: string
  portrait?: boolean
  eager?: boolean
  placeholder?: string
}) {
  const [broken, setBroken] = useState<string[]>([])
  const [shown, setShown] = useState<string | null>(null)
  const sources = [src, ...fallbacks].flatMap((image) => {
    if (!image) return []
    const frame = image.replace(/^(https:\/\/i\.ytimg\.com\/vi\/[\w-]+\/)oardefault\.jpg$/, '$1hqdefault.jpg')
    return [image, frame]
  })
  const url = sources.find((image) => !broken.includes(image))
  const ready = Boolean(url && shown === url)
  const style = portrait ? 'dk-thumb-portrait' : sources.length === 0 ? 'dk-thumb-none' : ''
  return (
    <span className={`dk-thumb ${style}`.trim()}>
      {!ready && (
        <span className="dk-thumb-placeholder" aria-hidden="true">
          <Icon name={platformIcon(platform)} />
          {placeholder && <span>{placeholder}</span>}
        </span>
      )}
      {url && (
        <img
          key={url}
          className={ready ? undefined : 'dk-wait'}
          src={url}
          alt=""
          onError={() => setBroken((images) => [...images, url])}
          onLoad={({ currentTarget: image }) => {
            // YouTube returns a 120 by 90 placeholder with some missing thumbnails.
            if (url.startsWith('https://i.ytimg.com/') && image.naturalWidth === 120 && image.naturalHeight === 90) {
              setBroken((images) => [...images, url])
            } else {
              setShown(url)
            }
          }}
          loading={eager ? 'eager' : 'lazy'}
        />
      )}
    </span>
  )
}

export function State({ state }: { state: Post['state'] }) {
  return (
    <span className={`dk-state dk-state-${state}`}>
      <i aria-hidden="true" />
      {STATE_WORDS[state]}
    </span>
  )
}

/** A bar on a shared scale. `part` is 0 to 1. */
export function Meter({ part }: { part: number }) {
  return (
    <svg className="dk-meter" width="100%" height="3" aria-hidden="true">
      <rect className="dk-meter-all" width="100%" height="3" />
      <rect width={`${Math.max(0, Math.min(1, part)) * 100}%`} height="3" />
    </svg>
  )
}

/* ---------- the bar on top ---------- */

export type Screen = 'home' | 'clips' | 'appeals' | 'campaigns' | 'research' | 'studio'
export type Go = (to: Screen, find?: string) => void

/** Opens Clips on Payouts instead of on a campaign; no campaign title can be this (UX16). */
export const PAYOUTS_VIEW = '\u0000payouts'
/** Opens Clips on Views instead of on a campaign; no campaign title can be this (UX400). */
export const VIEWS_VIEW = '\u0000views'

const SCREENS: [Screen, string, IconName][] = [
  ['home', 'Home', 'home'],
  ['clips', 'Clips', 'clips'],
  ['appeals', 'Appeals', 'appeal'],
  ['campaigns', 'Campaigns', 'target'],
  ['research', 'Research', 'research'],
  ['studio', 'Studio', 'cut']
]

function GlobalUpdateBanner() {
  const { notice, dismissed } = useAppUpdate()
  if (dismissed || !notice?.update_available) return null
  return (
    <div className="ux-update-bar" role="status">
      <p>
        Update v{notice.latest ?? 'new'} available{notice.current ? ` (running v${notice.current})` : ''}.
      </p>
      <div className="ux-update-acts">
        {notice.url && (
          <Btn icon="open" main onClick={() => openLink(notice.url)}>
            Download
          </Btn>
        )}
        <Btn icon="close" aria-label="Dismiss update" onClick={dismissAppUpdate} />
      </div>
    </div>
  )
}

export function TopBar({ here, go, showHome = true, viewsActive = false, chatActive = false, children }: {
  here: Screen
  go: Go
  showHome?: boolean
  viewsActive?: boolean
  chatActive?: boolean
  children: ReactNode
}) {
  return (
    <>
      <header className="dk-bar">
        <span className="rail-logo">publikclip</span>
        <nav className="dk-nav" aria-label="Screens">
          {SCREENS.filter(([id]) => id !== 'home' || showHome).map(([id, label, icon]) => (
            <button
              key={id}
              type="button"
              title={label}
              aria-current={here === id && !viewsActive && !chatActive ? 'page' : undefined}
              onClick={() => go(id)}
            >
              <Icon name={icon} />
              {label}
            </button>
          ))}
          <button
            type="button"
            title="Views"
            aria-current={here === 'clips' && viewsActive ? 'page' : undefined}
            onClick={() => go('clips', VIEWS_VIEW)}
          >
            <Icon name="eye" />
            Views
          </button>
          <button type="button" title="Chat" aria-current={chatActive ? 'page' : undefined} onClick={openAiChat}>
            <Icon name="send" />
            Chat
          </button>
        </nav>
        <div className="acc-bar-right">
          {children}
          <Btn icon="settings" ghost onClick={() => openSettings('ai')} aria-label="Settings" />
        </div>
      </header>
      <GlobalUpdateBanner />
    </>
  )
}

export function Shell({ here, go, feed, viewsActive = false, children }: { here: Screen; go: Go; feed: DeskFeed; viewsActive?: boolean; children: ReactNode }) {
  const { desk, reading, readable, errorCode, problem, read } = feed
  const [connectOpen, setConnectOpen] = useState(false)
  const { accounts } = useBotApp()
  const needsAccount = !desk && errorCode === 'no_accounts' && accounts.length === 0
  return (
    <div className="dk">
      <TopBar here={here} go={go} showHome={readable || errorCode === 'no_accounts' || here === 'home'} viewsActive={viewsActive}>
        <BotState feed={feed} />
        <Btn icon="refresh" ghost onClick={read} disabled={reading} aria-label="Read again" />
      </TopBar>
      {needsAccount ? (
        <div className="dk-problem dk-problem-act dk-connect-prompt">
          <p>Connect a social account to get started.</p>
          <Btn icon="plug" main onClick={() => setConnectOpen(true)}>Connect account</Btn>
        </div>
      ) : problem && (desk || (here !== 'home' && errorCode !== 'no_accounts')) && (
        <div className="dk-problem dk-problem-act" role="alert">
          <p>
            {problem} {desk && 'Showing the last read.'}
          </p>
          <Btn icon="refresh" onClick={read} disabled={reading}>
            {reading ? 'Reading' : 'Try again'}
          </Btn>
        </div>
      )}
      {children}
      {connectOpen && <ConnectDialog onClose={() => setConnectOpen(false)} />}
    </div>
  )
}

/* ---------- small views used by more than one screen ---------- */

export function Sheet({ title, wide, onClose, children, dismissible = true }: {
  title: string
  wide?: 'pic' | 'wide' | 'post'
  onClose: () => void
  children: (close: () => void) => ReactNode
  dismissible?: boolean
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    // no close on unmount: a removed dialog is closed, and the close event would clear the choice
    const box = ref.current
    if (!box || box.open) return
    box.showModal()
    // the browser focuses the first control, which can be at the end: start at the title instead
    box.focus({ preventScroll: true })
    box.scrollTop = 0
  }, [])
  return (
    <dialog
      ref={ref}
      tabIndex={-1}
      className={`dk-dialog${wide ? ` dk-dialog-${wide}` : ''}`}
      aria-label={title}
      onClose={(e) => e.target === ref.current && onClose()}
      onCancel={(e) => { if (!dismissible) e.preventDefault() }}
      onClick={(e) => dismissible && e.target === ref.current && ref.current?.close()}
    >
      <div className="dk-dialog-in">{children(() => ref.current?.close())}</div>
    </dialog>
  )
}

export function Fact({ name, children, note }: { name: string; children: ReactNode; note?: ReactNode }) {
  return (
    <div>
      <dt>{name}</dt>
      <dd>
        {children}
        {note && (
          <>
            {' '}
            <small>{note}</small>
          </>
        )}
      </dd>
    </div>
  )
}

/** Views of one post over time. The axis starts at zero. */
export function Trend({ points }: { points: Post['trend'] }) {
  const [at, setAt] = useState<number | null>(null)
  if (points.length < 2) return null
  const W = 320
  const H = 72
  const t = points.map((p) => Date.parse(p.at))
  const top = Math.max(1, ...points.map((p) => p.views))
  const x = (i: number) => 4 + ((t[i] - t[0]) / Math.max(1, t[t.length - 1] - t[0])) * (W - 8)
  const y = (v: number) => H - 4 - (v / top) * (H - 10)
  const shown = at ?? points.length - 1
  return (
    <figure className="dk-trend">
      <figcaption>
        {plural(points[shown].views, 'view')} <span>{fmtDay(points[shown].at)}</span>
      </figcaption>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        role="img"
        aria-label={`Views from ${fmtCount(points[0].views)} to ${fmtCount(points[points.length - 1].views)}`}
        onPointerLeave={() => setAt(null)}
        onPointerMove={(e) => {
          const box = e.currentTarget.getBoundingClientRect()
          const px = ((e.clientX - box.left) / box.width) * W
          setAt(points.reduce((best, _, i) => (Math.abs(x(i) - px) < Math.abs(x(best) - px) ? i : best), 0))
        }}
      >
        <line x1="0" x2={W} y1={H - 4} y2={H - 4} className="dk-axis" />
        <path d={points.map((p, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(p.views).toFixed(1)}`).join('')} />
        <circle cx={x(shown)} cy={y(points[shown].views)} r="4" />
      </svg>
    </figure>
  )
}

interface PostSheetProps {
  post: Post
  now: number
  accountLabel: string
  go: Go
  /** opens the editor; null when the clip's job is not on this computer */
  onEdit: (() => void) | null
  /** opens the Appeals view for a rejected clip */
  onAppeal?: (() => void) | null
  onClose: () => void
  /** optional extra controls (e.g. clip queue actions) rendered inside the dialog */
  extra?: ReactNode
  publishedLayout?: boolean
  more?: ReactNode
}

/** not online, so there are no views and no time of posting */
const OFFLINE = ['ready', 'waiting', 'held', 'blocked', 'made', 'failed']

function PublishedFacts({ post, accountLabel }: { post: Post; accountLabel: string }) {
  const postedDate = clipDate(post.postedAt)
  const { paid } = post
  const net =
    post.net !== null && (post.net > 0 || post.state === 'approved')
        ? post.net
        : post.earned != null && (post.earned > 0 || isSettled(post))
          ? post.earned
          : null
  const short = isShort(post)
  const estimate = paid === null && net === null && !isSettled(post) && !short ? post.estimate : null
  const engagement = post.engagement == null ? null : `${post.engagement.toFixed(2)}%`
  return (
    <dl className="dk-facts">
      {post.views !== null && (
        <Fact name="Views" note={short && post.payReason?.code !== 'below_min_views' && `of ${needWords(post.need, post.needExact)} views needed`}>
          {fmtCount(post.views)}
        </Fact>
      )}
      {post.marketViews !== null && <Fact name="Views the campaign counts">{fmtCount(post.marketViews)}</Fact>}
      {post.likes != null && <Fact name="Likes">{fmtCount(post.likes)}</Fact>}
      {post.comments != null && <Fact name="Comments">{fmtCount(post.comments)}</Fact>}
      {engagement !== null && (
        <Fact name="Engagement" note={post.engagementLikesOnly && 'Likes only'}>
          {post.engagementLikesOnly ? `At least ${engagement}` : engagement}
        </Fact>
      )}
      {paid !== null && <Fact name="Paid">{fmtUsd(paid)}</Fact>}
      {net != null && <Fact name="Approved for this post">{fmtUsd(net)}</Fact>}
      {estimate !== null && <Fact name="Our estimate">{fmtGuess(estimate)}</Fact>}
      {post.rate !== null && <Fact name="Pay per 1,000 views">{fmtRate(post.rate)}</Fact>}
      {accountLabel && accountLabel !== 'unknown' && <Fact name="Account">{accountLabel}</Fact>}
      {post.campaign && <Fact name="Campaign">{post.campaign}</Fact>}
      {postedDate && <Fact name="Posted"><time dateTime={post.postedAt ?? undefined}>{postedDate}</time></Fact>}
    </dl>
  )
}

export function PostSheet({ post, now, accountLabel, go, onEdit, onAppeal, onClose, extra, publishedLayout = false, more }: PostSheetProps) {
  const stored = OFFLINE.includes(post.state)
  const money = post.campaign !== null
  const settled = isSettled(post)
  const title = clipName(post, accountLabel, now)
  const { payReason } = post
  const belowMinimum = payReason?.code === 'below_min_views'
  const paymentNeed = belowMinimum ? payReason.need ?? post.need : post.need
  const progress = belowMinimum && payReason.have !== null && payReason.need !== null && payReason.need > 0
    ? { have: payReason.have, need: payReason.need, label: `${fmtCount(payReason.have)} of ${fmtCount(payReason.need)} views` }
    : null
  return (
    <Sheet title={title} wide="post" onClose={onClose}>
      {(close) => (
        <>
          <Thumb src={post.thumb} fallbacks={post.thumbFallbacks} platform={post.platform} portrait eager />
          <div className="dk-dialog-body">
            <div className="dk-post-heading">
              <h2>{title}</h2>
              <div className="dk-post-heading-actions">
                {more}
                <Btn icon="close" aria-label="Close" onClick={close} />
              </div>
            </div>
            <div className="dk-post-state">
              <span title={platformName(post.platform)} aria-label={platformName(post.platform)}>
                <Icon name={platformIcon(post.platform)} />
              </span>
              <State state={post.state} />
            </div>
            {payReason && (
              <div className="dk-pay-reason">
                <p>{payReason.text}</p>
                {progress && (
                  <div className="dk-pay-progress">
                    <progress aria-label={progress.label} max={progress.need} value={Math.max(0, Math.min(progress.have, progress.need))} />
                  </div>
                )}
              </div>
            )}
            {!publishedLayout && post.unpaid && post.state !== 'unpaid' && <p>{STATE_WORDS.unpaid}</p>}
            {!publishedLayout && post.warmup && <p>Only warms the account up. It earns nothing.</p>}
            {(!publishedLayout || post.state === 'rejected') && post.reason && !payReason && (
              <p className="dk-reason">{post.reason}</p>
            )}
            {!payReason && !post.reason && (post.state === 'rejected' || post.state === 'held' || post.state === 'blocked') && (
              <p className="dk-reason">Reason unknown</p>
            )}
            {publishedLayout ? <PublishedFacts post={post} accountLabel={accountLabel} /> : (
              <dl className="dk-facts">
                {!stored && (post.state !== 'unconfirmed' || post.views !== null) && (
                  <Fact name="Views" note={post.viewsAt && `read ${fmtAge(post.viewsAt, now)}`}>
                    {fmtCount(post.views)}
                  </Fact>
                )}
              {post.marketViews !== null && <Fact name="Views the campaign counts">{fmtCount(post.marketViews)}</Fact>}
              {money && !stored && !settled && (post.state !== 'unconfirmed' || post.estimate !== null) && (
                <Fact name="Our estimate" note={post.estimate !== null && paymentNeed === null && 'Minimum unknown'}>{fmtGuess(post.estimate)}</Fact>
              )}
              {(post.paid !== null || (post.state === 'paid' && post.net === null)) && <Fact name="Paid for this post">{fmtUsd(post.paid)}</Fact>}
              {settled && (post.net !== null || post.state === 'approved') && <Fact name="Approved for this post">{fmtUsd(post.net)}</Fact>}
              {money && ((!stored && post.state !== 'unconfirmed') || post.rate !== null) && <Fact name="Pay per 1,000 views">{fmtRate(post.rate)}</Fact>}
              {money && ((!stored && post.state !== 'unconfirmed') || paymentNeed !== null) && !progress && (
                <Fact name="Views before it pays">{needWords(paymentNeed, post.needExact || (belowMinimum && payReason.need !== null))}</Fact>
              )}
              {post.heldAt && Number.isFinite(Date.parse(post.heldAt)) && <Fact name="Held">{fmtAge(post.heldAt, now)}</Fact>}
              {accountLabel ? <Fact name="Account">{accountLabel}</Fact> : !post.reason && <Fact name="Account">No account yet</Fact>}
              {post.campaign && <Fact name="Campaign">{post.campaign}</Fact>}
              <Fact name={post.state === 'failed' || (!post.postedAt && post.triedAt) ? 'Tried' : stored ? 'Made' : 'Posted'}>
                <time dateTime={whenOf(post) ?? undefined}>{fmtAge(whenOf(post), now)}</time>
              </Fact>
            </dl>
            )}
            <Trend points={post.trend} />
            <div className="dk-dialog-actions">
              {post.url && (
                <Btn icon="open" main onClick={() => openLink(post.url!)}>
                  {publishedLayout ? 'Open' : `Open on ${platformName(post.platform)}`}
                </Btn>
              )}
              {onAppeal && (
                <Btn icon="appeal" main={!post.url} onClick={onAppeal}>
                  {publishedLayout ? 'Appeal' : 'Open appeal'}
                </Btn>
              )}
              {onEdit && (
                <Btn icon="edit" onClick={onEdit}>
                  Open in editor
                </Btn>
              )}
              {post.campaign && (
                <Btn icon="target" onClick={() => go('campaigns', post.campaign!)}>
                  Campaign
                </Btn>
              )}
            </div>
            {!publishedLayout && post.raw && (
              <details>
                <summary>Technical details</summary>
                <code>{post.raw}</code>
              </details>
            )}
            {extra}
          </div>
        </>
      )}
    </Sheet>
  )
}

/** OP6: a stated minimum alone is a lower bound, because the smallest payout can ask for more. */
export const needWords = (need: number | null, exact: boolean) =>
  need === null ? 'Unknown' : exact ? fmtCount(need) : `${fmtCount(need)} or more`
