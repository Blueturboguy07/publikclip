import { useEffect, useRef, useState } from 'react'
import { fmtCount, fmtDay, plural, STATE_WORDS } from './model'
import type { Post } from './model'

/** Views of every post by the time it went online. A mark opens its clip. Left out, title included, below two posts (OS8). `plain`: without the count. */
export default function Timeline({ rows, now, onOpen, plain = false }: { rows: Post[]; now: number; onOpen: (p: Post) => void; plain?: boolean }) {
  const [over, setOver] = useState<Post | null>(null)
  const box = useRef<HTMLDivElement>(null)
  const [W, setW] = useState(1000)
  useEffect(() => {
    if (!box.current) return
    const seen = new ResizeObserver(([e]) => setW(Math.max(300, Math.round(e.contentRect.width))))
    seen.observe(box.current)
    return () => seen.disconnect()
  }, [])
  const points = rows.filter((p) => p.views !== null && Number.isFinite(Date.parse(p.postedAt ?? '')))
  // the box stays, so that its width is known once there are posts
  if (points.length < 2) return <div ref={box} className="dk-timeline-none" />
  const H = 168
  const foot = 24
  const t = points.map((p) => Date.parse(p.postedAt!))
  const from = Math.min(...t)
  const to = Math.max(...t)
  const top = Math.max(1, ...points.map((p) => p.views!))
  // a round number at or above the best post
  const step = 10 ** Math.floor(Math.log10(top))
  const roof = Math.ceil(top / step) * step
  const x = (at: number) => 72 + ((at - from) / Math.max(1, to - from)) * (W - 96)
  const y = (v: number) => H - foot - (v / roof) * (H - foot - 12)
  const label = (p: Post) => `${plural(p.views!, 'view')}, ${p.title ?? p.campaign ?? STATE_WORDS[p.state]}, ${fmtDay(p.postedAt, now)}`
  return (
    <div className="dk-timeline" ref={box}>
      <p className="dk-timeline-read" aria-hidden="true">
        {over ? (
          <>
            <strong>{fmtCount(over.views)}</strong> {over.views === 1 ? 'view' : 'views'} <span>{over.title ?? over.campaign ?? STATE_WORDS[over.state]}, {fmtDay(over.postedAt, now)}</span>
          </>
        ) : (
          <>
            Views by posting time {!plain && <span>{plural(points.length, 'post')} with known views</span>}
          </>
        )}
      </p>
      <svg width={W} height={H} viewBox={`0 0 ${W} ${H}`} role="group" aria-label="Views by posting time">
        {[0, roof / 2, roof].map((v) => (
          <g key={v}>
            <line x1="72" x2={W} y1={y(v)} y2={y(v)} className="dk-axis" />
            <text x="64" y={y(v) + 4} textAnchor="end">{fmtCount(v)}</text>
          </g>
        ))}
        <text x="72" y={H - 4}>{fmtDay(points[t.indexOf(from)].postedAt, now)}</text>
        <text x={W - 24} y={H - 4} textAnchor="end">{fmtDay(points[t.indexOf(to)].postedAt, now)}</text>
        {points.map((p, i) => (
          <g
            key={p.id}
            role="button"
            tabIndex={0}
            aria-label={label(p)}
            className="dk-mark"
            onPointerEnter={() => setOver(p)}
            onPointerLeave={() => setOver(null)}
            onFocus={() => setOver(p)}
            onBlur={() => setOver(null)}
            onClick={() => onOpen(p)}
            onKeyDown={(e) => {
              if (e.key !== 'Enter' && e.key !== ' ') return
              e.preventDefault()
              onOpen(p)
            }}
          >
            <rect x={x(t[i]) - 6} y="0" width="12" height={H - foot} className="dk-mark-hit" />
            <line x1={x(t[i])} x2={x(t[i])} y1={y(0)} y2={y(p.views!)} />
            <circle cx={x(t[i])} cy={y(p.views!)} r="4" />
          </g>
        ))}
      </svg>
    </div>
  )
}
