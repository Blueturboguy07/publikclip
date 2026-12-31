/** What the editor preview shares with `pipeline/publikclip_pipeline/edits/auto_replay.py` and the headline label of
 * `autoclip_profile/cards.py` (ED15): the played ranges of an automatic clip and the look of its headline. */
import type { EditContext, EditState } from './types'

export interface Piece {
  start: number
  end: number
  /** Where this piece starts in the finished clip. */
  at: number
}

type Range = [number, number]

function withoutCuts(ranges: Range[], ctx: EditContext, edit: EditState): Range[] {
  if (!edit.remove_dead_space) return ranges
  const cuts = ctx.auto_cuts.filter((c, i) => !c.kept && !edit.disabled_cuts.includes(i))
  const left = ranges.flatMap(([a, b]) => {
    const out: Range[] = []
    let cursor = a
    for (const c of cuts) {
      if (c.end <= cursor || c.start >= b) continue
      if (c.start > cursor) out.push([cursor, c.start])
      cursor = Math.max(cursor, c.end)
    }
    if (cursor < b) out.push([cursor, b])
    return out
  })
  return left.length ? left : ranges
}

function placed(ranges: Range[]): Piece[] {
  let at = 0
  return ranges.map(([start, end]) => {
    const piece = { start, end, at }
    at += end - start
    return piece
  })
}

/** The source ranges the finished clip plays, in order. Null for a clip the automatic run did not cut. */
export function editPieces(ctx: EditContext, edit: EditState): Piece[] | null {
  const original = ctx.automatic_ranges
  if (!original?.length) return null
  const first = Math.min(...original.map((r) => r[0]))
  const last = Math.max(...original.map((r) => r[1]))
  let ranges = original.map(([a, b]): Range => [Math.max(a, edit.start), Math.min(b, edit.end)])
  if (edit.start < first) ranges.unshift([edit.start, Math.min(first, edit.end)])
  if (edit.end > last) ranges.push([Math.max(last, edit.start), edit.end])
  ranges = ranges.filter(([a, b]) => b > a)
  if (!ranges.length) ranges = [[edit.start, edit.end]]
  return placed(withoutCuts(ranges, ctx, edit))
}

export function piecesDuration(pieces: Piece[]): number {
  const last = pieces[pieces.length - 1]
  return last.at + last.end - last.start
}

/** The piece that holds source time `t`; else the next one in the source, else the last one played. */
export function pieceAt(pieces: Piece[], t: number, near = 0): number {
  const holds = (p?: Piece) => Boolean(p && t >= p.start - 0.001 && t < p.end)
  if (holds(pieces[near])) return near
  const exact = pieces.findIndex(holds)
  if (exact >= 0) return exact
  const next = pieces.findIndex((p) => p.start >= t)
  return next >= 0 ? next : pieces.length - 1
}

export function toOutputTime(pieces: Piece[], t: number, near = 0): number {
  const p = pieces[pieceAt(pieces, t, near)]
  return p.at + Math.min(Math.max(t - p.start, 0), p.end - p.start)
}

export function toSourceTime(pieces: Piece[], out: number): number {
  const p = pieces.find((x) => out < x.at + x.end - x.start) ?? pieces[pieces.length - 1]
  return Math.min(p.end, p.start + Math.max(0, out - p.at))
}

/** Crop of an automatic clip at source time `t`, from the segment that holds it. */
export function cropAt(ctx: EditContext, t: number): number[] | null {
  const all = (ctx.trajectories ?? []).filter((x) => x.frames.length)
  if (!all.length) return null
  const seg = all.find((x) => t >= x.start && t < x.end) ?? (t < all[0].start ? all[0] : all[all.length - 1])
  const i = Math.floor((t - seg.start) * seg.fps)
  return seg.frames[Math.min(Math.max(i, 0), seg.frames.length - 1)]
}

/** Width of the characters 32 to 126 of Archivo Black at 100 px per em. */
const WIDTHS = [
  33, 33, 50, 66, 67, 100, 89, 28, 39, 39, 56, 66, 33, 33, 33, 28, 67, 67, 67, 67, 67, 67, 67, 67, 67, 67, 33, 33, 66,
  66, 66, 61, 74, 78, 78, 78, 78, 72, 67, 83, 83, 39, 67, 83, 67, 94, 83, 83, 72, 83, 78, 72, 72, 83, 78, 100, 78, 78,
  72, 39, 28, 39, 66, 50, 33, 67, 67, 67, 67, 67, 39, 67, 67, 33, 33, 67, 33, 100, 67, 67, 67, 67, 44, 61, 44, 67, 61,
  94, 67, 61, 56, 39, 28, 39, 66
]
const OTHER_WIDTHS: Record<string, number> = { '\u201c': 50, '\u201d': 50, '\u2018': 28, '\u2019': 28, '\u2026': 100 }

function width100(line: string): number {
  let w = 0
  for (const ch of line) w += WIDTHS[ch.charCodeAt(0) - 32] ?? OTHER_WIDTHS[ch] ?? 67
  return w
}

const LABEL_SIZE = 84
const LABEL_MAX_W = 960
const LABEL_EM = 1000 / 1347
const LABEL_HIGH = 1.32
const LABEL_PAD = 0.42
const EMOJI_W = 1.1
const EMOJI_GAP = 0.24
const EMOJI_NEXT = 0.08

export interface HeadlineLook {
  text: string
  center_y: number
  size: number | null
  rows: number | null
  /** Picture files that stand behind the last word. */
  emoji: string[]
}

export interface LabelLayout {
  lines: string[]
  /** Pixels per em on the 1080 x 1920 frame. */
  em: number
  lineHeight: number
  pad: number
  centerY: number
  emoji: string[]
  emojiSize: number
  emojiGap: number
  emojiNext: number
}

/** `hook_layout` of the engine: the white labels behind each line of the headline. */
export function layoutLabel(text: string, look: HeadlineLook): LabelLayout {
  const same = text === look.text
  const size = same ? look.size : null
  const rows = same ? look.rows : null
  const words = text.trim().split(/\s+/).filter(Boolean)
  const n = look.emoji.length
  const tail = n ? (EMOJI_GAP + n * EMOJI_W + (n - 1) * EMOJI_NEXT) * 100 : 0

  const widest = (lines: string[]) =>
    Math.max(...lines.map((line, i) => width100(line) + (i === lines.length - 1 ? tail : 0)))
  const split = (ws: string[], count: number): string[] => {
    if (count <= 1 || ws.length < 2) return [ws.join(' ')]
    let best = [ws.join(' ')]
    let bestW = Infinity
    for (let k = 1; k < ws.length - (count - 2); k++) {
      const lines = [ws.slice(0, k).join(' '), ...split(ws.slice(k), count - 1)]
      const w = widest(lines)
      if (w < bestW) {
        best = lines
        bestW = w
      }
    }
    return best
  }
  const width = (lines: string[], fs: number) => (widest(lines) / 100 + 2 * LABEL_PAD) * LABEL_EM * fs
  const largest = (lines: string[], top: number) => Math.min(top, LABEL_MAX_W / width(lines, 1))
  const usual = (lines: string[]) => LABEL_SIZE * (lines.length > 2 ? 0.655 : 1)

  let lines: string[]
  let fs: number
  if (size) {
    const options = (rows ? [rows] : [1, 2, 3]).map((r) => split(words, r))
    lines = options.find((x) => width(x, size) <= LABEL_MAX_W) ?? options[options.length - 1]
    fs = largest(lines, size)
  } else if (rows) {
    lines = split(words, rows)
    fs = largest(lines, usual(lines))
  } else {
    lines = split(words, 1)
    fs = largest(lines, LABEL_SIZE)
    if (width(lines, LABEL_SIZE) > LABEL_MAX_W && words.length > 1) {
      lines = split(words, 2)
      fs = largest(lines, LABEL_SIZE)
      if (fs < 0.75 * LABEL_SIZE && words.length > 2) {
        lines = split(words, 3)
        fs = largest(lines, LABEL_SIZE * 0.655)
      }
    }
  }
  const em = LABEL_EM * Math.max(1, Math.floor(fs))
  return {
    lines, em, lineHeight: LABEL_HIGH * em, pad: LABEL_PAD * em, centerY: look.center_y, emoji: look.emoji,
    emojiSize: EMOJI_W * em, emojiGap: EMOJI_GAP * em, emojiNext: EMOJI_NEXT * em
  }
}
