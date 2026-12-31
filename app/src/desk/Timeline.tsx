import { useEffect, useRef, useState } from 'react'
import { fmtCount, fmtDay, plural, STATE_WORDS } from './model'
import type { Post } from './model'

/** How far a dot is from the pointer before it no longer counts as pointed at. */
const REACH = 22
/** The least distance between two dots, in px. */
const APART = 4
/** Views are drawn on a log-type scale that starts at 0: the best clips do not press all others onto the zero line (OS8a). */
const lift = (v: number) => Math.log1p(v / 100)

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
  const H = 236
  const foot = 24
  const t = points.map((p) => Date.parse(p.postedAt!))
  const from = Math.min(...t)
  const to = Math.max(...t)
  const top = Math.max(1, ...points.map((p) => p.views!))
  // a round number at or above the best post
  const step = 10 ** Math.floor(Math.log10(top))
  const roof = Math.ceil(top / step) * step
  const x = (at: number) => 72 + ((at - from) / Math.max(1, to - from)) * (W - 96)
  const y = (v: number) => H - foot - (lift(v) / lift(roof)) * (H - foot - 12)
  const dots: { p: Post; cx: number; cy: number }[] = []
  // two posts on one spot are moved apart sideways by a few pixels, so that each can be pointed at
  // the nearest free spot over the whole width; only when a line is full do dots stand closer
  const spotFor = (self: Post, home: number, cy: number) => (apart: number) => {
    // free places begin and end where a dot is exactly that far away, so the nearest is one of these
    const near = dots.filter((d) => d.p !== self && Math.abs(d.cy - cy) < apart)
    const edges = near.flatMap((d) => {
      const off = Math.sqrt(apart ** 2 - (d.cy - cy) ** 2) + 1e-6
      return [d.cx - off, d.cx + off]
    })
    return [home, 72, W - 6, ...edges]
      .filter((cx) => cx >= 72 && cx <= W - 6 && near.every((d) => Math.hypot(d.cx - cx, d.cy - cy) >= apart))
      .sort((a, b) => Math.abs(a - home) - Math.abs(b - home))[0] ?? null
  }
  points.forEach((p, i) => {
    const cy = y(p.views!)
    const home = x(t[i])
    const spot = spotFor(p, home, cy)
    dots.push({ p, cx: spot(APART) ?? spot(APART / 2) ?? spot(1) ?? home, cy })
  })
  // a dot that got a too close neighbour later moves away while it still can; every move frees dots, so this ends
  for (let moved = true; moved; ) {
    moved = false
    for (const d of dots) {
      if (dots.every((o) => o === d || Math.hypot(o.cx - d.cx, o.cy - d.cy) >= APART)) continue
      const cx = spotFor(d.p, d.cx, d.cy)(APART)
      if (cx !== null) [d.cx, moved] = [cx, true]
    }
  }
  const inTime = [...dots].sort((a, b) => a.cx - b.cx).map((d) => String(d.p.id))
  // every tenfold from 100, unless it would touch the top line
  const lines = [0, ...[1e2, 1e3, 1e4, 1e5, 1e6, 1e7, 1e8, 1e9].filter((v) => v < roof && y(v) - y(roof) > 14), roof]
  // the best three are drawn larger; their views and title are read out above the graph, never written into it
  const best = dots.filter((d) => d.p.views! > 0).sort((a, b) => b.p.views! - a.p.views!).slice(0, 3)
  /** The dot nearest to the pointer, so a crowded day never hides one behind another. */
  const at = (e: { clientX: number; clientY: number; currentTarget: SVGSVGElement }) => {
    const r = e.currentTarget.getBoundingClientRect()
    let found: Post | null = null
    let near = REACH
    for (const d of dots) {
      const far = Math.hypot(e.clientX - r.left - d.cx, e.clientY - r.top - d.cy)
      if (far < near || (far === near && (!found || d.p.views! > found.views!))) [found, near] = [d.p, far]
    }
    return found
  }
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
      <svg width={W} height={H} viewBox={`0 0 ${W} ${H}`} role="group" aria-label="Views by posting time"
        onPointerMove={(e) => setOver(at(e))}
        onPointerLeave={() => setOver(null)}
        onClick={(e) => {
          const p = at(e)
          if (p) onOpen(p)
        }}
        style={{ cursor: over ? 'pointer' : undefined }}
      >
        {lines.map((v) => (
          <g key={v}>
            <line x1="72" x2={W - 6} y1={y(v)} y2={y(v)} className="dk-axis" />
            <text x="64" y={y(v) + 4} textAnchor="end">{fmtCount(v)}</text>
          </g>
        ))}
        <text x="72" y={H - 4}>{fmtDay(points[t.indexOf(from)].postedAt, now)}</text>
        <text x={W - 24} y={H - 4} textAnchor="end">{fmtDay(points[t.indexOf(to)].postedAt, now)}</text>
        {dots.map(({ p, cx, cy }) => (
          <g
            key={p.id}
            role="button"
            data-post={p.id}
            tabIndex={0}
            aria-label={label(p)}
            className={over === p ? 'dk-mark dk-mark-on' : 'dk-mark'}
            onFocus={() => setOver(p)}
            onBlur={() => setOver(null)}
            onClick={(e) => {
              // only a press without a pointer (keyboard, screen reader) lands here: the graph itself takes the pointer
              e.stopPropagation()
              onOpen(p)
            }}
            onKeyDown={(e) => {
              if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {
                e.preventDefault()
                const next = inTime[inTime.indexOf(String(p.id)) + (e.key === 'ArrowRight' ? 1 : -1)]
                const marks = e.currentTarget.parentElement?.querySelectorAll<SVGGElement>('.dk-mark') ?? []
                for (const m of marks) if (m.dataset.post === next) m.focus()
                return
              }
              if (e.key !== 'Enter' && e.key !== ' ') return
              e.preventDefault()
              onOpen(p)
            }}
          >
            <circle cx={cx} cy={cy} r={best.some((b) => b.p === p) ? 6 : 4} />
          </g>
        ))}
      </svg>
    </div>
  )
}
