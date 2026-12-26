// Research: what our own results say, always with the number of posts behind it. Rules RE1 to RE7 in docs/INVARIANTS.md.
import type { ResearchSuggestion } from '../types'
import { sourceName } from './campaigns'
import { clean, httpsOnly, lookup, num, text } from './model'
import type { Phase, Post } from './model'
import type { RawChange, RawStatus } from './types'

/** RE2: fewer posts than this say little */
export const ENOUGH = 5

export interface Arm {
  name: string
  n: number
  value: number | null
  enough: boolean
}
export interface Lesson {
  id: string
  title: string
  arms: Arm[]
}

const DIMENSIONS: Record<string, string> = {
  hook_archetype: 'Opening',
  length_bucket: 'Length',
  caption_preset: 'Caption style',
  hour_block: 'Time of day',
  campaign_group: 'Campaign'
}
const HOURS: Record<string, string> = {
  night: 'Night, 22 to 6',
  morning: 'Morning, 6 to 12',
  afternoon: 'Afternoon, 12 to 17',
  evening: 'Evening, 17 to 22'
}
const armName = (dimension: string, arm: string) => {
  if (dimension === 'hour_block' && lookup(HOURS, arm)) return HOURS[arm]
  if (dimension === 'length_bucket') return `${arm.replace('-', ' to ')} seconds`
  const paid = dimension === 'campaign_group' && /^([^:]+):([^:]+)$/.exec(arm)
  if (paid) return `${plainName(sourceName(paid[1]))}, ${paid[2] === 'cpm' ? 'paid per view' : plainName(paid[2]).toLowerCase()}`
  return plainName(arm)
}

export interface ChangeWords {
  /** RE7: lines with the same topic replace each other */
  topic: string
  words: string
  /** posts of the group it is about */
  n: number | null
  /** the bot chose by its estimate of the pay */
  byPay: boolean
  /** the line as sent, only for "Technical details" */
  raw: string | null
}

/** what a line is about, in the bot's own words for it */
const ABOUT: [RegExp, string][] = [
  [/^campaign group /, 'campaign_group'],
  [/^clip length /, 'length_bucket'],
  [/^hook style /, 'hook_archetype'],
  [/^caption style /, 'caption_preset'],
  [/^advisory only, /, 'hour_block']
]

/** RE6: what a change came to, in one plain sentence. A line the app cannot read is never drawn as sent. */
export function changeWords(c: { line?: string | null; dimension?: string | null }): ChangeWords {
  const raw = text(c.line)
  const line = (raw ?? '').replace(/^Learning: */, '')
  const id = text(c.dimension) ?? ABOUT.find(([re]) => re.test(line))?.[1] ?? null
  const title = (d: string) => lookup(DIMENSIONS, d) ?? plainName(d)
  const count = (re: RegExp) => num(Number(re.exec(line)?.[1] ?? NaN))
  const say = (topic: string, words: string, n: number | null = null, byPay = false): ChangeWords => ({ topic, words, n, byPay, raw })

  const group = /^campaign group (.+?) priority x(\d+(?:\.\d+)?)->x(\d+(?:\.\d+)?)/.exec(line)
  if (group) {
    const turn = Number(group[3]) - Number(group[2])
    const how = turn > 0 ? 'more often' : turn < 0 ? 'less often' : 'as often as before'
    return say('campaign_group', `Campaign: ${armName('campaign_group', group[1])} is picked ${how}`, count(/over (\d+) posts?/), true)
  }
  const pool = /^pool for (\S+) kept at previous value/.exec(line)
  if (pool) return say(pool[1], `${title(pool[1])}: kept as before`)
  const hour = /^advisory only, (\S+) posts/.exec(line)
  if (hour) return say('hour_block', `${title('hour_block')}: ${armName('hour_block', hour[1])} looked best`, count(/(\d+) posts? vs/), true)
  const top = /\(best (.+?): /.exec(line)?.[1]
  if (id && top)
    return say(id, `${title(id)}: ${armName(id, top)} looked best`, count(/(\d+) posts? vs/) ?? count(/(\d+) posts?\)\.?\s*$/), true)
  if (id && /^(campaign group|clip length|hook style|caption style) mix /.test(line)) return say(id, `${title(id)}: the mix changed`)
  if (/^paused\b/.test(line)) return say('learning', 'Learning paused: too few posts yet')
  if (/^active after /.test(line)) return say('learning', 'Learning started')
  if (/^reset\b/.test(line)) return say('learning', 'Learning started over')
  return say('other', 'The bot changed what it prefers')
}

/** RE7: the newest line of every topic, and all older ones apart. Both newest first, a line without a time last. */
export function byTopic(changes: RawChange[]): { newest: RawChange[]; earlier: RawChange[] } {
  const at = (c: RawChange) => Date.parse(text(c.ts) ?? '') || -Infinity
  const seen = new Set<string>()
  const newest: RawChange[] = []
  const earlier: RawChange[] = []
  for (const c of changes.filter((c) => text(c.line)).sort((a, b) => (at(a) === at(b) ? 0 : at(b) - at(a)))) {
    const { topic } = changeWords(c)
    ;(seen.has(topic) ? earlier : newest).push(c)
    seen.add(topic)
  }
  return { newest, earlier }
}
/** the bot's own name, only without the underscores */
function plainName(s: string) {
  const plain = s.replace(/_+/g, ' ').trim() || s
  return plain[0].toUpperCase() + plain.slice(1)
}

const best = (a: Arm, b: Arm) => Number(b.enough) - Number(a.enough) || (b.value ?? -Infinity) - (a.value ?? -Infinity) || b.n - a.n

/** RE1: the bot's own table. Null when it is not sent. An arm without a count is left out, an unknown dimension is not. */
export function lessons(status: RawStatus | null): Lesson[] | null {
  const rows = status && clean(status).research?.learned
  if (!rows) return null
  const ids = new Set([...Object.keys(DIMENSIONS), ...rows.flatMap((r) => text(r.dimension) ?? [])])
  return [...ids].flatMap((id) => {
    const arms = rows.flatMap((r) => {
      const n = num(r.n)
      const arm = text(r.arm)
      if (text(r.dimension) !== id || !n || !arm) return []
      return [{ name: armName(id, arm), n, value: num(r.views_mean), enough: n >= ENOUGH }]
    })
    return arms.length ? [{ id, title: lookup(DIMENSIONS, id) ?? plainName(id), arms: arms.sort(best) }] : []
  })
}

/** RE5: why a list of `research` has nothing to draw. */
export function whyEmpty(status: RawStatus | null, list: 'learned' | 'references', phase: Phase): 'reading' | 'unknown' | 'unread' | 'not_sent' | 'none' {
  if (!status || phase !== 'ok') return phase === 'first' ? 'reading' : 'unknown'
  const research = clean(status).research
  if (research === null || research?.[list] === null) return 'unread'
  return research?.[list] ? 'none' : 'not_sent'
}

function median(xs: number[]): number {
  const s = [...xs].sort((a, b) => a - b)
  const m = s.length >> 1
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2
}

/** RE3: middle view count per group, over the posts whose views are known. */
export function viewsBy(id: string, title: string, posts: Post[], of: (p: Post) => string | null): Lesson {
  const groups = new Map<string, number[]>()
  for (const p of posts) {
    const g = of(p)
    if (g !== null && p.views !== null) groups.set(g, [...(groups.get(g) ?? []), p.views])
  }
  const arms = [...groups].map(([name, v]) => ({ name, n: v.length, value: median(v), enough: v.length >= ENOUGH }))
  return { id, title, arms: arms.sort(best) }
}

export interface Reference {
  id: string
  url: string
  title: string
  channel: string | null
  platform: string
  thumb: string | null
  views: number | null
  followers: number | null
  /** times the channel's usual views */
  perf: number | null
  why: string | null
  stale: boolean
  /** the app's own suggestion, when it can be used for a clip */
  own: ResearchSuggestion | null
}

const hostOf = (url: string) => /^https:\/\/(?:\w+\.)?(youtube|instagram|tiktok|twitch)\./.exec(url)?.[1] ?? (url.startsWith('https://youtu.be/') ? 'youtube' : '')

/** RE4: put away in the app, or too old */
export const isGone = (s: { status?: string | null }) => s.status === 'dismissed' || s.status === 'expired'

/** RE4: one row per address, best performing against its channel first. */
export function references(status: RawStatus | null, own: ResearchSuggestion[]): Reference[] {
  const out = new Map<string, Reference>()
  const gone = new Set<string>()
  for (const r of (status && clean(status).research?.references) ?? []) {
    const url = httpsOnly(r.url)
    if (url && isGone(r)) gone.add(url)
    if (!url || out.has(url) || isGone(r)) continue
    out.set(url, {
      id: url,
      url,
      title: text(r.title) ?? url,
      channel: text(r.channel),
      platform: text(r.platform)?.toLowerCase() ?? hostOf(url),
      thumb: httpsOnly(r.thumbnail),
      views: num(r.metrics?.views),
      followers: num(r.metrics?.followers),
      perf: num(r.metrics?.perf),
      why: text(r.reason),
      stale: r.stale === true,
      own: null
    })
  }
  for (const s of own) {
    if (s.kind !== 'reference' || !httpsOnly(s.url) || isGone(s)) continue
    const known = out.get(s.url)
    if (known) {
      known.own = s
      continue
    }
    if (gone.has(s.url)) continue
    out.set(s.url, {
      id: s.id,
      url: s.url,
      title: s.title || s.url,
      channel: s.channel || null,
      platform: hostOf(s.url),
      thumb: httpsOnly(s.thumbnail),
      views: num(s.metrics?.views),
      followers: num(s.metrics?.followers),
      perf: num(s.metrics?.perf),
      why: s.reason || null,
      stale: s.stale,
      own: s
    })
  }
  return [...out.values()].sort((a, b) => (b.perf ?? -1) - (a.perf ?? -1) || (b.views ?? -1) - (a.views ?? -1))
}
