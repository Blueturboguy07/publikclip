// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { computeAccessibleName } from 'dom-accessibility-api'
import * as fc from 'fast-check'
import { afterEach, describe, expect, it, vi } from 'vitest'
import Timeline from '../src/desk/Timeline'
import type { Post } from '../src/desk/model'
import { ago, NOW, row } from './make'

const graphName = 'Views by posting time'
const left = 137
const top = 83

function post(id: string, minutesAgo: number, views: number, title = 'Clip ' + id) {
  return row({ id, postedAt: ago(minutesAgo), views, title })
}

const denseRows = [
  ...Array.from({ length: 126 }, (_, i) => post('daily-' + i, 30_240 - i * 236, (i * 17) % 39)),
  ...Array.from({ length: 8 }, (_, i) => post('burst-' + i, 420 + (i % 3), 7)),
  post('mid-a', 9_000, 1_019),
  post('mid-b', 4_501, 2_372),
  post('mid-c', 1_103, 3_988),
  post('runner-up', 6, 20_342, 'The quiet reveal'),
  post('winner', 1, 29_363, 'The final cut'),
  post('zero', 18_000, 0),
]

class ChartResizeObserver {
  targets = new Set<Element>()

  constructor(private callback: ResizeObserverCallback) {
    observers.add(this)
  }

  observe(target: Element) { this.targets.add(target) }
  unobserve(target: Element) { this.targets.delete(target) }
  disconnect() { this.targets.clear() }

  report(width: number) {
    const contentRect = new DOMRect(0, 0, width, 400)
    const contentBoxSize = [{ inlineSize: width, blockSize: 400 }]
    const entries = Array.from(this.targets, target => ({
      target, contentRect, contentBoxSize, borderBoxSize: contentBoxSize, devicePixelContentBoxSize: contentBoxSize,
    }))
    if (entries.length) this.callback(entries, this)
  }
}

const observers = new Set<ChartResizeObserver>()

afterEach(() => {
  cleanup()
  observers.clear()
  vi.unstubAllGlobals()
})

function mount(rows: Post[], width = 960) {
  vi.stubGlobal('ResizeObserver', ChartResizeObserver)
  const onOpen = vi.fn<(post: Post) => void>()
  const { container, unmount } = render(<Timeline rows={rows} now={NOW} onOpen={onOpen} />)
  act(() => observers.forEach(observer => observer.report(width)))
  return { container, onOpen, unmount, width }
}

type Chart = ReturnType<typeof mount>
type Point = { x: number, y: number }

function numberAttr(element: Element, attribute: string) {
  const value = element.getAttribute(attribute)
  expect(value, attribute + ' on ' + element.tagName).not.toBeNull()
  const number = Number(value)
  expect(Number.isFinite(number), attribute + '=' + value).toBe(true)
  return number
}

function graph(chart: Chart) {
  const svg = within(chart.container).getByRole('group', { name: graphName })
  expect(svg.localName).toBe('svg')
  const viewBox = svg.getAttribute('viewBox')?.trim().split(/[ ,]+/).map(Number)
  const height = viewBox?.[3] ?? numberAttr(svg, 'height')
  const unitsWide = viewBox?.[2] ?? chart.width
  const box = new DOMRect(left, top, chart.width, height * chart.width / unitsWide)
  vi.spyOn(svg, 'getBoundingClientRect').mockReturnValue(box)
  const toClient = ({ x, y }: Point) => ({
    clientX: left + (x - (viewBox?.[0] ?? 0)) * chart.width / unitsWide,
    clientY: top + (y - (viewBox?.[1] ?? 0)) * box.height / height,
  })
  const dots = within(svg).getAllByRole('button').map(button => {
    const circles = button.querySelectorAll('circle')
    expect(circles).toHaveLength(1)
    const circle = circles[0]
    const x = numberAttr(circle, 'cx')
    const y = numberAttr(circle, 'cy')
    return { button, circle, x, y, name: computeAccessibleName(button) }
  })
  return { svg, dots, move: (p: Point) => fireEvent.pointerMove(svg, toClient(p)),
    click: (p: Point) => fireEvent.click(svg, toClient(p)), scale: chart.width / unitsWide }
}

function startingCount(text: string) {
  const prefix = text.trim().match(/^\d+(?:[,\u00a0\u202f]\d{3})*/)?.[0]
  return prefix === undefined ? NaN : Number(prefix.replace(/\D/g, ''))
}

function dotFor(figure: ReturnType<typeof graph>, views: number) {
  const matches = figure.dots.filter(dot => startingCount(dot.name) === views)
  expect(matches, 'dots named with ' + views + ' views').toHaveLength(1)
  return matches[0]
}

function textOutsideSvg(node: Node, svg: Element): string {
  if (node === svg) return ''
  if (node.nodeType === Node.TEXT_NODE) return node.textContent ?? ''
  return Array.from(node.childNodes, child => textOutsideSvg(child, svg)).join('')
}

function reading(chart: Chart, figure: ReturnType<typeof graph>) {
  return textOutsideSvg(chart.container, figure.svg)
}

function expectReading(chart: Chart, figure: ReturnType<typeof graph>, clip: Post) {
  const text = reading(chart, figure)
  expect(text).toContain(clip.title!)
  const count = text.match(/([\d,\u00a0\u202f]+)\s+views?\b/i)?.[1].trim()
  expect(startingCount(count ?? ''), text).toBe(clip.views)
}

type Figure = ReturnType<typeof graph>

function plotBounds(figure: Figure) {
  const lines = [...figure.svg.querySelectorAll('line')]
    .filter(line => line.getAttribute('y1') === line.getAttribute('y2') && line.getAttribute('x1') !== line.getAttribute('x2'))
    .map(line => {
      const x1 = numberAttr(line, 'x1')
      const x2 = numberAttr(line, 'x2')
      return { min: Math.min(x1, x2), max: Math.max(x1, x2), y: numberAttr(line, 'y1') }
    })
  expect(lines.length, 'horizontal plot lines').toBeGreaterThan(0)
  return lines.sort((a, b) => b.y - a.y)[0]
}

function expectDotSpacing(figure: Figure) {
  const { min, max } = plotBounds(figure)
  const separation = (4 - 1e-6) / figure.scale
  for (const dot of figure.dots) {
    const others = figure.dots.filter(other => other !== dot)
    const neighbor = others.find(other => Math.hypot(other.x - dot.x, other.y - dot.y) < separation)
    if (!neighbor) continue

    // Each neighbor excludes an open interval on this dot's horizontal line.
    // Scan the intervals from left to right so even a subpixel gap counts.
    const blocked = others.flatMap(other => {
      const dy = Math.abs(other.y - dot.y)
      if (dy >= separation) return []
      const dx = Math.sqrt(separation ** 2 - dy ** 2)
      return [{ start: other.x - dx, end: other.x + dx }]
    }).sort((a, b) => a.start - b.start)
    let firstFreeX = min
    for (const { start, end } of blocked) {
      if (start >= firstFreeX) break
      firstFreeX = Math.max(firstFreeX, end)
    }
    const distance = Math.hypot(neighbor.x - dot.x, neighbor.y - dot.y) * figure.scale
    expect(firstFreeX, `${dot.name} at x=${dot.x.toFixed(3)} is ${distance.toFixed(3)} px from ${neighbor.name} at x=${neighbor.x.toFixed(3)}, with room at x=${firstFreeX.toFixed(3)} on y=${dot.y.toFixed(3)}`)
      .toBeGreaterThan(max)
  }
}

const axisNumber = /^\d+(?:[,\u00a0\u202f]\d{3})*(?:\.\d+)?\s*[kKmM]?$/
const compactCount = new Intl.NumberFormat('en-US', { notation: 'compact' })

function expectNoPostText(figure: Figure, rows: Post[], state: string) {
  const { min, max } = plotBounds(figure)
  const written = [...figure.svg.querySelectorAll('text, foreignObject')].flatMap(element => {
    const text = element.textContent?.trim() ?? ''
    if (element.localName === 'text' && element.hasAttribute('x') && axisNumber.test(text)) {
      const x = numberAttr(element, 'x')
      if (x < min || x > max) return []
    }
    return [text]
  }).join('\n')
  expect(written, state).not.toMatch(/\bviews?\b/i)
  const numbers = (written.match(/\d+(?:[,\u00a0\u202f]\d{3})*(?:\.\d+)?(?:\s*[kKmM]\b)?/g) ?? [])
    .map(value => value.replace(/[,\s]/g, '').toLowerCase())
  for (const clip of rows) {
    expect(written, state).not.toContain(clip.title!)
    // Zero can appear as part of an axis date or time. A zero-views label
    // with a title or views unit is already covered by the text checks.
    if (clip.views === 0) continue
    const abbreviated = compactCount.format(clip.views!).toLowerCase()
    expect(numbers, state).not.toContain(String(clip.views))
    expect(numbers, state).not.toContain(abbreviated)
  }
  expect(written.split('\n'), state).not.toContain('0')
}

function expectReadingAbove(chart: Chart, figure: Figure, clip: Post) {
  const linesAbove = [...chart.container.querySelectorAll('*')]
    .filter(element => !element.contains(figure.svg)
      && Boolean(element.compareDocumentPosition(figure.svg) & Node.DOCUMENT_POSITION_FOLLOWING))
    .map(element => element.textContent ?? '')
  const readingLine = linesAbove.find(text => text.includes(clip.title!) && /^\s*[\d,\u00a0\u202f]+\s+views?\b/i.test(text))
  expect(readingLine, 'reading line above the plot for ' + clip.title).toBeDefined()
  expect(startingCount(readingLine ?? '')).toBe(clip.views)
}

function scaleChecks(figure: ReturnType<typeof graph>, counts: number[]) {
  const baseline = dotFor(figure, 0).y
  const topCount = Math.max(...counts)
  const plotHeight = baseline - dotFor(figure, topCount).y
  expect(plotHeight).toBeGreaterThan(0)
  const expectedY = (views: number) =>
    baseline - plotHeight * Math.log1p(views / 100) / Math.log1p(topCount / 100)
  for (const count of counts) {
    expect(dotFor(figure, count).y, 'height at ' + count + ' of ' + topCount).toBeCloseTo(expectedY(count), 1)
  }
  const labels = [...figure.svg.querySelectorAll('text')].filter(label =>
    axisNumber.test(label.textContent?.trim() ?? ''),
  )
  expect(labels.length, 'numeric axis labels').toBeGreaterThanOrEqual(2)
  const horizontalLines = [...figure.svg.querySelectorAll('line')].filter(line =>
    line.getAttribute('y1') === line.getAttribute('y2') && line.getAttribute('x1') !== line.getAttribute('x2'),
  )
  for (const label of labels) {
    const raw = label.textContent!.trim().replace(/[,\u00a0\u202f]/g, '')
    const multiplier = /k$/i.test(raw) ? 1_000 : /m$/i.test(raw) ? 1_000_000 : 1
    const views = Number.parseFloat(raw) * multiplier
    const labelY = numberAttr(label, 'y')
    const lineYs = horizontalLines.map(line => numberAttr(line, 'y1'))
    const nearest = lineYs.sort((a, b) => Math.abs(a - labelY) - Math.abs(b - labelY))[0]
    expect(nearest, 'axis line labelled ' + raw).toBeCloseTo(expectedY(views), 1)
  }
}

describe('Views by posting time', () => {
  it.each([360, 960])('OS8a points at and opens each of 140 clips at its own centre at width %i', width => {
    const chart = mount(denseRows, width)
    const figure = graph(chart)
    expect(figure.dots).toHaveLength(denseRows.length)
    const openedIds: string[] = []
    const failures: string[] = []
    const byTitle = new Map(denseRows.map(clip => [clip.title, clip]))
    const escapedTitles = denseRows.map(clip => clip.title!.replace(/[.*+?^\x24{}()|[\]\\]/g, '\\$&'))
    const title = new RegExp('\\b(?:' + escapedTitles.join('|') + ')\\b')
    for (const dot of figure.dots) {
      act(() => dot.button.focus())
      const expected = byTitle.get(reading(chart, figure).match(title)?.[0] ?? null)
      act(() => dot.button.blur())
      figure.move(dot)
      const pointed = byTitle.get(reading(chart, figure).match(title)?.[0] ?? null)
      const count = chart.onOpen.mock.calls.length
      figure.click(dot)
      const opened = chart.onOpen.mock.calls.slice(count).map(([clip]) => clip.id)
      openedIds.push(...opened)
      if (!expected || expected.id !== pointed?.id || opened.length !== 1 || opened[0] !== expected.id) {
        failures.push(dot.name + ': focused ' + expected?.id + ', pointed ' + pointed?.id + ', opened ' + opened.join(', '))
      }
    }
    expect.soft(failures).toEqual([])
    expect(openedIds.sort()).toEqual(denseRows.map(clip => clip.id).sort())
  }, 120_000)

  it.each([360, 900, 960])('OS8a leaves 4 px between dots whenever there is room on the line at width %i', width => {
    expectDotSpacing(graph(mount(denseRows, width)))
  })

  it('OS8a reads and opens the nearest dot within 22 px and clears the reading on leave', () => {
    const first = post('first', 300, 100)
    const middle = post('middle', 200, 100)
    const last = post('last', 100, 100)
    const chart = mount([last, first, middle])
    const figure = graph(chart)
    const [a, b, c] = [...figure.dots].sort((p, q) => p.x - q.x)
    expect(reading(chart, figure)).not.toContain(middle.title!)
    for (const [point, clip] of [[{ x: a.x + 21 / figure.scale, y: a.y }, first],
      [{ x: b.x - 21 / figure.scale, y: b.y }, middle], [c, last]] as const) {
      figure.move(point)
      expectReading(chart, figure, clip)
      figure.click(point)
      expect(chart.onOpen).toHaveBeenLastCalledWith(clip)
    }
    for (const point of [{ x: b.x + 23 / figure.scale, y: b.y }, { x: (a.x + b.x) / 2, y: b.y }]) {
      figure.move(point)
      expect(reading(chart, figure)).not.toContain(middle.title!)
      figure.click(point)
    }
    expect(chart.onOpen.mock.calls.map(([clip]) => clip.id)).toEqual(['first', 'middle', 'last'])
    figure.move(b)
    expectReading(chart, figure, middle)
    fireEvent.pointerLeave(figure.svg)
    expect(reading(chart, figure)).not.toContain(middle.title!)
  })

  it('OS8a includes a dot exactly 22 px from the pointer', () => {
    const rows = [post('low', 300, 10), post('middle', 200, 100), post('high', 100, 900)]
    const chart = mount(rows)
    const figure = graph(chart)
    const dot = dotFor(figure, 100)
    const point = { x: dot.x - 22 / figure.scale, y: dot.y }
    figure.move(point)
    expect.soft(reading(chart, figure), 'pointer at 22 px').toContain('Clip middle')
    figure.click(point)
    expect(chart.onOpen.mock.calls.map(([clip]) => clip.id)).toEqual(['middle'])
  })

  it('OS8a chooses the closer of two dots inside the same 22 px neighbourhood', () => {
    const rows = [post('early', 3_000, 111), post('close-a', 200, 40), post('close-b', 199, 41), post('late', 1, 500)]
    const chart = mount(rows)
    const figure = graph(chart)
    const a = dotFor(figure, 40)
    const b = dotFor(figure, 41)
    expect(Math.hypot(a.x - b.x, a.y - b.y) * figure.scale).toBeLessThan(22)
    for (const [source, other, clip] of [[a, b, rows[1]], [b, a, rows[2]]] as const) {
      const near = { x: 0.75 * source.x + 0.25 * other.x, y: 0.75 * source.y + 0.25 * other.y }
      figure.move(near)
      expectReading(chart, figure, clip)
      figure.click(near)
    }
    expect(chart.onOpen.mock.calls.map(([clip]) => clip.id)).toEqual(['close-a', 'close-b'])
  })

  it('OS8a opens on Enter and Space and follows time order with arrows at both ends', async () => {
    const first = post('first', 300, 17)
    const second = post('second', 200, 101)
    const third = post('third', 100, 62)
    const chart = mount([third, first, second])
    const figure = graph(chart)
    const user = userEvent.setup()
    const a = dotFor(figure, 17).button
    const b = dotFor(figure, 101).button
    const c = dotFor(figure, 62).button
    act(() => a.focus())
    expectReading(chart, figure, first)
    await user.keyboard('{ArrowLeft}')
    expect(document.activeElement).toBe(a)
    await user.keyboard('{Enter}')
    await user.keyboard('{ArrowRight}')
    expect(document.activeElement).toBe(b)
    expectReading(chart, figure, second)
    await user.keyboard(' ')
    await user.keyboard('{ArrowRight}{ArrowRight}')
    expect(document.activeElement).toBe(c)
    expectReading(chart, figure, third)
    await user.keyboard('{ArrowLeft}{ArrowLeft}')
    expect(document.activeElement).toBe(a)
    expect(chart.onOpen.mock.calls.map(([clip]) => clip.id)).toEqual(['first', 'second'])
  })

  it.each([{ counts: [0, 1] }, { counts: [0, 1, 2, 3] },
    { counts: [0, 7, 43, 1_019, 3_988, 20_342, 29_363] }])(
    'OS8a scales dots and labelled axis lines for counts $counts',
    ({ counts }) => {
      const figure = graph(mount(counts.map((views, i) => post(String(i), 1_000 - i * 100, views))))
      scaleChecks(figure, counts)
    },
  )

  it('OS8a puts all-zero clips on the bottom line with equal dot sizes', () => {
    const rows = [post('zero-a', 300, 0), post('zero-b', 200, 0), post('zero-c', 100, 0)]
    const figure = graph(mount(rows))
    const bottom = Math.max(...[...figure.svg.querySelectorAll('line')]
      .filter(line => line.getAttribute('y1') === line.getAttribute('y2'))
      .map(line => numberAttr(line, 'y1')))
    expect(figure.dots.map(dot => dot.y)).toEqual([bottom, bottom, bottom])
    expect(new Set(figure.dots.map(dot => numberAttr(dot.circle, 'r'))).size).toBe(1)
  })

  it.each([360, 960])('OS8a gives only the best three larger dots at width %i, including a right-edge and untitled clip', width => {
    const rows = [
      post('bottom', 1_000, 0),
      post('fourth', 800, 1_219, 'Fourth place'),
      post('third', 550, 3_988, 'Third'),
      { ...post('second', 310, 20_342), title: null },
      post('right', 1, 29_363, 'Final cut'),
    ]
    const figure = graph(mount(rows, width))
    const radius = (views: number) => numberAttr(dotFor(figure, views).circle, 'r')
    expect(radius(1_219)).toBe(radius(0))
    for (const views of [29_363, 20_342, 3_988]) {
      expect(radius(views), 'radius of dot for ' + views + ' views').toBeGreaterThan(radius(1_219))
    }
  })

  it('OS8a keeps generated post titles and views out of the drawing and reads the active dot above it', () => {
    fc.assert(fc.property(
      fc.uniqueArray(fc.integer({ min: 10_001, max: 39_999 }), { minLength: 4, maxLength: 8 }),
      fc.oneof(fc.constant(360), fc.integer({ min: 900, max: 1_200 })),
      (counts, width) => {
        const rows = [0, ...counts].map((views, i) => post('reading-' + i, 1_000 - i * 100, views))
        const chart = mount(rows, width)
        try {
          const figure = graph(chart)
          expectNoPostText(figure, rows, 'idle')
          for (const clip of rows) {
            const dot = dotFor(figure, clip.views!)
            figure.move(dot)
            expectNoPostText(figure, rows, 'hovering ' + clip.title)
            expectReadingAbove(chart, figure, clip)
            fireEvent.pointerLeave(figure.svg)
            act(() => dot.button.focus())
            expectNoPostText(figure, rows, 'focused ' + clip.title)
            expectReadingAbove(chart, figure, clip)
            act(() => dot.button.blur())
          }
        } finally {
          chart.unmount()
        }
      },
    ), { seed: 20261229, numRuns: 20 })
  })

  it('OS8 omits posts without known views or a known time and still plots zero views', () => {
    const chart = mount([
      post('zero', 500, 0), post('twelve', 200, 12),
      { ...post('unknown-views', 350, 9), views: null },
      { ...post('unknown-time', 350, 999), postedAt: null },
    ])
    const figure = graph(chart)
    expect(figure.dots.map(dot => startingCount(dot.name)).sort((a, b) => a - b)).toEqual([0, 12])
  })

  it.each([0, 1])('OS8 leaves out the whole graph with %i eligible posts', known => {
    const chart = mount([
      ...Array.from({ length: known }, () => post('zero', 500, 0)),
      { ...post('unknown-views', 350, 9), views: null },
      { ...post('unknown-time', 350, 999), postedAt: null },
    ])
    expect(screen.queryByRole('group', { name: graphName })).toBeNull()
    expect(chart.container.textContent?.trim()).toBe('')
    expect(chart.container.querySelector('svg')).toBeNull()
  })

  it('OS8a property: staggering coincident posts preserves the logarithmic heights and separates their centres', () => {
    fc.assert(fc.property(
      fc.uniqueArray(fc.integer({ min: 1, max: 35_000 }), { minLength: 2, maxLength: 9 }),
      fc.oneof(fc.constant(360), fc.integer({ min: 900, max: 1_200 })),
      (values, width) => {
        const rows = [post('baseline', 500, 0), ...values.map((v, i) => post('sample-' + i, 200, v))]
        rows.push(post('duplicate', 200, values[0]))
        const chart = mount(rows, width)
        try {
          const figure = graph(chart)
          const baseline = dotFor(figure, 0).y
          const topCount = Math.max(...values)
          const peak = figure.dots.find(dot => startingCount(dot.name) === topCount)!
          expect(figure.dots.map(dot => startingCount(dot.name)).sort((a, b) => a - b))
            .toEqual([0, ...values, values[0]].sort((a, b) => a - b))
          expect(baseline - peak.y).toBeGreaterThan(0)
          for (const dot of figure.dots) {
            const count = startingCount(dot.name)
            const expected = baseline - (baseline - peak.y) * Math.log1p(count / 100) / Math.log1p(topCount / 100)
            expect(dot.y).toBeCloseTo(expected, 1)
          }
          expectDotSpacing(figure)
        } finally {
          chart.unmount()
        }
      },
    ), { seed: 20261229, numRuns: 30 })
  })
})
