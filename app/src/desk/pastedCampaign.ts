import type { BotPlatform } from '../types'

export type PastedSource = 'clipping' | 'tryshoot' | 'promotefun'
export const PASTED_PLATFORMS = ['youtube', 'instagram', 'tiktok'] as const

export interface PastedTerms {
  title: string
  platforms: BotPlatform[]
  cpm: string
  minViews: string
  cap: string
  budget: string
  end: string
  footage: string
}

export function isPastedSource(source: string): source is PastedSource {
  return source === 'clipping' || source === 'tryshoot' || source === 'promotefun'
}

export function pastedSource(link: string): PastedSource | null {
  const parts = /^https:\/\/(www\.)?(clipping\.net|promote\.fun|tryshoot\.com)\/([^?#\s\\]+)(?:[?#][^\s\\]*)?$/i.exec(link.trim())
  if (!parts || !parts[3].replaceAll('/', '')) return null
  const host = parts[2].toLowerCase()
  if (host === 'clipping.net') return 'clipping'
  return host === 'promote.fun' ? 'promotefun' : 'tryshoot'
}

export function webLink(value: string): boolean {
  if (!/^https?:\/\/[^/\s\\]/.test(value) || /[\s\\]/.test(value)) return false
  try {
    const url = new URL(value)
    return !!url.hostname && !url.username && !url.password
  } catch {
    return false
  }
}

export function missingRuleLink(reason: string): string | null {
  const url = /^rules link not read: (.+)$/.exec(reason)?.[1]
  return url && webLink(url) ? url : null
}

const USD = /^(?:USD\s*\$?\s*|\$\s*)?((?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?|\.\d+)\s*([km])?(?:\s*(?:USD|dollars?))?$/i

function numberText(value: string, kind: 'positive' | 'budget' | 'views'): string {
  const match = USD.exec(value.trim())
  if (!match || kind === 'views' && /[$a-z]/i.test(value.replace(/[km]\s*$/i, ''))) return ''
  const exponent = match[2]?.toLowerCase() === 'm' ? 'e6' : match[2] ? 'e3' : ''
  const number = Number(match[1].replaceAll(',', '') + exponent)
  if (!Number.isFinite(number) || number < 0 || kind === 'positive' && !number ||
      kind === 'views' && !Number.isSafeInteger(number)) return ''
  const result = String(number)
  return /e/i.test(result) || result.length > 24 ? '' : result
}

const MONTHS = ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november', 'december']

function endDate(value: string): string {
  const iso = /^(\d{4})-(\d{2})-(\d{2})(T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2}))?$/.exec(value)
  const written = /^([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})$/.exec(value)
  const dayFirst = /^(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})$/.exec(value)
  const monthName = (written?.[1] ?? dayFirst?.[2] ?? '').toLowerCase()
  const month = MONTHS.findIndex((name) => name === monthName || name.slice(0, 3) === monthName) + 1
  const day = iso?.[3] ?? (written?.[2] ?? dayFirst?.[1] ?? '').padStart(2, '0')
  const year = iso?.[1] ?? written?.[3] ?? dayFirst?.[3]
  if (!year || year === '0000' || !iso && !month) return ''
  const date = [year, iso?.[2] ?? String(month).padStart(2, '0'), day].join('-')
  const midnight = new Date(date + 'T00:00:00Z')
  if (!Number.isFinite(+midnight) || midnight.toISOString().slice(0, 10) !== date) return ''
  if (iso?.[4] && (/^T24/.test(iso[4]) || !Number.isFinite(Date.parse(value)))) return ''
  return iso?.[4] ? value : date
}

function platformList(value: string): string {
  const words = value.toLowerCase().replace(/,\s*and\s+/g, ', ').split(/\s*(?:,|\/|\||&|\+|\band\b)\s*|\s+(?=youtube|instagram|tiktok)/)
  const platforms = words.map((p) => {
    if (/^youtube(?: shorts)?$/.test(p)) return 'youtube'
    if (/^instagram(?: reels)?$/.test(p)) return 'instagram'
    if (p === 'tiktok') return 'tiktok'
    return ''
  })
  return platforms.every(Boolean) ? PASTED_PLATFORMS.filter((p) => platforms.includes(p)).join(',') : ''
}

const lineText = (line: string) => line.trim().replace(/^(?:[-*•]|\d+[.)])\s+/, '').replaceAll('**', '').trim()

function footageLinks(lines: string[]): string {
  const urls = new Set<string>()
  let section = false
  for (const line of lines) {
    const label = /^(?:source footage|footage(?: links?)?|raw footage|source videos?|clip sources?)\s*(?::\s*(.*))?$/i.exec(line)
    if (label) section = true
    else if (line && !/^(?:https?:\/\/|\[.*?\]\(https?:\/\/)/.test(line)) section = false
    if (section) {
      const value = label?.[1] ?? (label ? '' : line)
      for (const match of value.matchAll(/\[[^\]]*\]\((https?:\/\/[^\s)]+)\)|(https?:\/\/[^\s<>[\]]+)/g)) {
        const url = match[1] ?? match[2]
        if (webLink(url)) urls.add(url)
      }
    }
  }
  return [...urls].join('\n')
}

/** Only read explicit, unambiguous terms from the pasted text. */
export function readPastedTerms(text: string): PastedTerms {
  const lines = text.split(/\r?\n/).map(lineText)
  const collect = (pattern: RegExp, convert: (part: string) => string = (part) => part) => {
    const candidates = new Set(lines.flatMap((line, i) => {
      const next = lines[i + 1] ?? ''
      const sameLine = pattern.exec(line)
      if (sameLine?.[1].trim()) return [convert(sameLine[1].trim())]
      const label = line.replace(/:$/, '')
      if (label.includes(':') || label === line && !next) return []
      // the value may sit on the line below its label
      const below = pattern.exec(label + ': ' + (/^[a-z][a-z /-]*:/i.test(next) ? '' : next))
      return below ? [convert(below[1].trim())] : []
    }))
    return candidates.size === 1 ? [...candidates][0] : ''
  }
  const leading = lines.find(Boolean)
  if (leading && /^#\s+/.test(leading)) {
    const heading = leading.replace(/^#\s+/, '')
    if (!/^(?:rules|brief|overview|campaign(?: brief| rules| details| overview)?|requirements)$/i.test(heading)) {
      lines[lines.indexOf(leading)] = 'Campaign title: ' + heading
    }
  }
  const title = collect(/^(?:campaign(?: name| title)?|title):\s*(.*)$/i)
  const rate = /\s*(?:\/|per)\s*1,?000\s+views?$/i
  const cpm = collect(/^(?:cpm|pay per 1,?000 views|rate per 1,?000 views|(?:pay|payout|pay rate|rate)(?=:\s*.+(?:\/|per)\s*1,?000\s+views?$)):\s*(.*)$/i,
    (value) => numberText(value.replace(rate, ''), 'positive'))
  return {
    title: [...title].length <= 200 ? title : '',
    platforms: collect(/^(?:platforms?|allowed platforms|post(?:ing)? platforms):\s*(.*)$/i, platformList)
      .split(',').filter((p): p is BotPlatform => PASTED_PLATFORMS.some((platform) => platform === p)),
    cpm,
    minViews: collect(/^(?:min(?:imum)?\.? views(?: required)?|views? minimum|views needed|views required):\s*(.*)$/i,
      (value) => numberText(value.replace(/\s+views?$/i, ''), 'views')),
    cap: collect(/^(?:cap per (?:post|clip)|max(?:imum)?(?: payout| pay| earnings)? per (?:post|clip)|(?:post|clip) cap):\s*(.*)$/i,
      (value) => numberText(value, 'positive')),
    budget: collect(/^(?:remaining budget|budget (?:left|remaining)|(?:remaining|available) campaign budget):\s*(.*)$/i,
      (value) => numberText(value, 'budget')),
    end: collect(/^(?:end date|ends(?: at| on)?|deadline|campaign end(?: date|s)?):\s*(.*)$/i, endDate),
    footage: footageLinks(lines)
  }
}
