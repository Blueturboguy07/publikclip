import { useEffect, useRef, useState } from 'react'
import type { ButtonHTMLAttributes, ReactNode } from 'react'
import { clipName, fmtAge, fmtCount, fmtDay, fmtGuess, fmtRate, fmtUsd, isSettled, plural, STATE_WORDS, whenOf } from './model'
import type { Post } from './model'
import { openLink } from './source'
import type { DeskFeed } from './useDesk'
import './desk.css'

/** Parts shared by Home, Clips, Campaigns and Research. */

const ICONS = {
  home: 'M4 11l8-7 8 7M6 9.5V20h12V9.5M10 20v-6h4v6',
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
  video: 'M4 5h16v14H4zM10 9.5v5l4.5-2.5z'
} as const
export type IconName = keyof typeof ICONS

export function Icon({ name }: { name: IconName }) {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
      <path d={ICONS[name]} />
    </svg>
  )
}

export const platformIcon = (p: string): IconName => (p === 'youtube' || p === 'instagram' ? p : 'video')
const PLATFORM_WORDS: Record<string, string> = {
  youtube: 'YouTube',
  instagram: 'Instagram',
  tiktok: 'TikTok',
  x: 'X',
  facebook: 'Facebook'
}
export const platformName = (p: string) => PLATFORM_WORDS[p] ?? (p || 'Unknown')

interface BtnProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  icon: IconName
  main?: boolean
}

/** Every button has a sign. Without children it needs an aria-label. */
export function Btn({ icon, main, children, className, ...rest }: BtnProps) {
  return (
    <button
      type="button"
      title={children ? undefined : rest['aria-label']}
      {...rest}
      className={`dk-btn${main ? ' dk-btn-main' : ''}${children ? '' : ' dk-btn-icon'}${className ? ` ${className}` : ''}`}
    >
      <Icon name={icon} />
      {children}
    </button>
  )
}

export function Thumb({ src, platform }: { src: string | null; platform: string }) {
  const [broken, setBroken] = useState<string[]>([])
  const [shown, setShown] = useState<string | null>(null)
  // OS10: every video has the second one, older ones have no upright picture
  const url = src && [src, src.replace(/^(https:\/\/i\.ytimg\.com\/vi\/[\w-]+\/)oardefault\.jpg$/, '$1hqdefault.jpg')].find((u) => !broken.includes(u))
  if (!src) return <span className="dk-thumb dk-thumb-none"><Icon name={platformIcon(platform)} /></span>
  return (
    <span className="dk-thumb">
      {(!url || shown !== url) && <Icon name={platformIcon(platform)} />}
      {url && (
        <img
          key={url}
          className={shown === url ? undefined : 'dk-wait'}
          src={url}
          alt=""
          onError={() => setBroken((b) => [...b, url])}
          onLoad={({ currentTarget: i }) => {
            // YouTube's blank picture for "there is none"
            if (url.startsWith('https://i.ytimg.com/') && i.naturalWidth === 120 && i.naturalHeight === 90) setBroken((b) => [...b, url])
            else setShown(url)
          }}
          loading="lazy"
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

export type Screen = 'home' | 'clips' | 'campaigns' | 'research' | 'studio'
export type Go = (to: Screen, find?: string) => void

const SCREENS: [Screen, string, IconName][] = [
  ['home', 'Home', 'home'],
  ['clips', 'Clips', 'clips'],
  ['campaigns', 'Campaigns', 'target'],
  ['research', 'Research', 'research'],
  ['studio', 'Studio', 'cut']
]

export function Shell({ here, go, feed, children }: { here: Screen; go: Go; feed: DeskFeed; children: ReactNode }) {
  const { desk, reading, readable, errorCode, phase, problem, now, read } = feed
  const light = !desk || phase !== 'ok' ? 'led-off' : desk.stale || desk.running === false ? 'led-err' : 'led-on'
  return (
    <div className="dk">
      <header className="dk-bar">
        <span className="rail-logo">publikclip</span>
        <nav className="dk-nav" aria-label="Screens">
          {SCREENS.filter(([id]) => id !== 'home' || readable || errorCode === 'no_accounts' || here === 'home').map(([id, label, icon]) => (
            <button key={id} type="button" aria-current={here === id ? 'page' : undefined} onClick={() => go(id)}>
              <Icon name={icon} />
              {label}
            </button>
          ))}
        </nav>
        <div className="dk-live" role="status">
          <span className={`led ${light}`} aria-hidden="true" />
          {desk ? `Bot reported ${fmtAge(desk.at, now)}` : reading ? 'Reading the bot' : 'Not connected'}
        </div>
        <Btn icon="refresh" onClick={read} disabled={reading} aria-label="Read again" />
      </header>
      {problem && (desk || here !== 'home') && (
        <div className="dk-problem dk-problem-act" role="alert">
          <p>
            {problem} {desk ? 'Showing the last read.' : 'What the bot knows is missing here.'}
          </p>
          <Btn icon="refresh" onClick={read} disabled={reading}>
            {reading ? 'Reading' : 'Try again'}
          </Btn>
        </div>
      )}
      {children}
    </div>
  )
}

/* ---------- small views used by more than one screen ---------- */

export function Sheet({ title, wide, onClose, children }: { title: string; wide?: 'pic' | 'wide'; onClose: () => void; children: (close: () => void) => ReactNode }) {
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
      onClick={(e) => e.target === ref.current && ref.current?.close()}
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
  onClose: () => void
  /** optional extra controls (e.g. clip queue actions) rendered inside the dialog */
  extra?: ReactNode
}

/** not online, so there are no views and no time of posting */
const OFFLINE = ['ready', 'waiting', 'held', 'blocked', 'made', 'failed']

export function PostSheet({ post, now, accountLabel, go, onEdit, onClose, extra }: PostSheetProps) {
  const stored = OFFLINE.includes(post.state)
  const money = post.campaign !== null
  const settled = isSettled(post)
  return (
    <Sheet title={clipName(post, accountLabel, now)} wide={post.thumb ? 'pic' : undefined} onClose={onClose}>
      {(close) => (
        <>
          {post.thumb && <Thumb src={post.thumb} platform={post.platform} />}
          <div className="dk-dialog-body">
            <h2>{clipName(post, accountLabel, now)}</h2>
            <State state={post.state} />
            {post.unpaid && post.state !== 'unpaid' && <p>{STATE_WORDS.unpaid}</p>}
            {post.warmup && <p>Only warms the account up. It earns nothing.</p>}
            {(post.reason || post.state === 'rejected' || post.state === 'held' || post.state === 'blocked') && (
              <p className="dk-reason">{post.reason ?? 'Reason unknown'}</p>
            )}
            {post.raw && (
              <details>
                <summary>Technical details</summary>
                <code>{post.raw}</code>
              </details>
            )}
            <Trend points={post.trend} />
            <dl className="dk-facts">
              {!stored && (
                <Fact name="Views" note={post.viewsAt && `read ${fmtAge(post.viewsAt, now)}`}>
                  {fmtCount(post.views)}
                </Fact>
              )}
              {post.marketViews !== null && <Fact name="Views the campaign counts">{fmtCount(post.marketViews)}</Fact>}
              {money && !stored && !settled && (
                <Fact name="Our estimate" note={post.estimate !== null && post.need === null && 'Minimum unknown'}>{fmtGuess(post.estimate)}</Fact>
              )}
              {(post.paid !== null || (post.state === 'paid' && post.net === null)) && <Fact name="Paid for this post">{fmtUsd(post.paid)}</Fact>}
              {settled && (post.net !== null || post.state === 'approved') && <Fact name="Approved for this post">{fmtUsd(post.net)}</Fact>}
              {money && (!stored || post.rate !== null) && <Fact name="Pay per 1,000 views">{fmtRate(post.rate)}</Fact>}
              {money && (!stored || post.need !== null) && <Fact name="Views before it pays">{needWords(post.need, post.needExact)}</Fact>}
              {post.heldAt && Number.isFinite(Date.parse(post.heldAt)) && <Fact name="Held">{fmtAge(post.heldAt, now)}</Fact>}
              <Fact name={post.state === 'failed' || (!post.postedAt && post.triedAt) ? 'Tried' : stored ? 'Made' : 'Posted'} note={accountLabel || (!post.reason && 'No account yet')}>
                {fmtAge(whenOf(post), now)}
              </Fact>
            </dl>
            {extra}
            <div className="dk-dialog-actions">
              {post.url && (
                <Btn icon="open" main onClick={() => openLink(post.url!)}>
                  Open on {platformName(post.platform)}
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
              <Btn icon="close" onClick={close}>
                Close
              </Btn>
            </div>
          </div>
        </>
      )}
    </Sheet>
  )
}

/** OP6: a stated minimum alone is a lower bound, because the smallest payout can ask for more. */
export const needWords = (need: number | null, exact: boolean) =>
  need === null ? 'Unknown' : exact ? fmtCount(need) : `${fmtCount(need)} or more`
