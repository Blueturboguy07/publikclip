/**
 * Plain words for a run: why it stopped and what to do, how long it takes,
 * and what the publik API part costs. Pure functions (no Tauri, no React) so
 * `node --test app/tests/runhelp.test.ts` checks them.
 *
 * Blind test, Dec 11 2026: a failed run showed raw Python text with no advice
 * and no Retry (6 of 6 sessions); nothing said how long a run takes (the first
 * run of a 6-minute video took 22 to 31 minutes) or what one video costs.
 */

export const STAGE_ORDER = [
  'ingest', 'asr', 'diarize', 'events', 'candidates', 'score', 'camera', 'render'
] as const

export const STAGE_LABELS: Record<string, string> = {
  ingest: 'INGEST',
  asr: 'TRANSCRIBE',
  diarize: 'SPEAKERS',
  events: 'LISTEN',
  candidates: 'SCAN',
  score: 'JUDGE',
  camera: 'DIRECT',
  render: 'RENDER'
}

export type StopKind = 'credit' | 'signin' | 'busy' | 'network' | 'memory' | 'disk' | 'file' | 'audio' | 'other'

export interface Stop {
  /** pipeline stage name ("diarize"), or null when the error names none */
  stage: string | null
  kind: StopKind
  /** one sentence: what happened */
  title: string
  /** one or two sentences: what to do */
  advice: string
  /** the pipeline's own text, for "Show details" */
  detail: string
}

/** "diarize: ImportError: ..." -> ["diarize", "ImportError: ..."] */
export function splitStage(raw: string): [string | null, string] {
  const m = /^([a-z_]+): ([\s\S]*)$/.exec(raw.trim())
  if (m && (STAGE_ORDER as readonly string[]).includes(m[1])) return [m[1], m[2]]
  return [null, raw.trim()]
}

const has = (text: string, ...needles: (string | RegExp)[]) =>
  needles.some((n) => (typeof n === 'string' ? text.toLowerCase().includes(n.toLowerCase()) : n.test(text)))

/** Why a run stopped and what to do next, from the pipeline's error text. */
export function explainStop(raw: string, fallbackStage: string | null = null): Stop {
  const [named, text] = splitStage(raw)
  const stage = named ?? fallbackStage
  const at = stage ? ` at ${STAGE_LABELS[stage] ?? stage.toUpperCase()}` : ''
  const keep = stage
    ? ` The finished steps are kept, so Try again starts at ${STAGE_LABELS[stage] ?? stage.toUpperCase()}.`
    : ' The finished steps are kept.'
  const base = { stage, detail: raw.trim() }

  if (has(text, 'needs more balance', 'balance is too low', 'insufficient', 'out of credit', ' 402', 'payment required')) {
    return {
      ...base,
      kind: 'credit',
      title: `The run stopped${at}: your publik balance is used up.`,
      advice: 'Add credit to your publik balance, or use your own Gemini key in brain & keys. Then press Try again.' + keep
    }
  }
  if (has(text, 'not linked', 'sign in', 'signed out', 'install_revoked', 'key_revoked', 'invalid_api_key', 'revoked')) {
    return {
      ...base,
      kind: 'signin',
      title: `The run stopped${at}: this computer is not signed in to publik any more.`,
      advice: 'Open brain & keys and sign in again, or use your own key. Then press Try again.' + keep
    }
  }
  const dl = /model download failed for ([\w.-]+): HTTP (\d{3})/i.exec(text)
  if (dl && dl[2] !== '429' && !dl[2].startsWith('5')) {
    return {
      ...base,
      kind: 'network',
      title: `The run stopped${at}: the server that holds a model file refused the download (HTTP ${dl[2]}).`,
      advice: 'This is not a rate limit. Press Try again. If it fails again, check that your network or VPN allows downloads, then send a bug report.' + keep
    }
  }
  if (has(text, 'rate limit', 'too many requests', /\b429\b/, /\b403\b/)) {
    return {
      ...base,
      kind: 'busy',
      title: `The run stopped${at}: a server refused the request for now (too many requests).`,
      advice: 'Wait 5 to 10 minutes, then press Try again.' + keep
    }
  }
  if (has(text, 'no space left', 'errno 28', 'disk is full', 'not enough space')) {
    return {
      ...base,
      kind: 'disk',
      title: `The run stopped${at}: the disk is full.`,
      advice: 'Free some disk space (the first run needs about 5 GB), then press Try again.' + keep
    }
  }
  if (has(text, 'memoryerror', 'out of memory', 'cannot allocate', 'bad_alloc', 'not enough memory', 'killed')) {
    return {
      ...base,
      kind: 'memory',
      title: `The run stopped${at}: this computer ran out of memory.`,
      advice: 'Close other apps, then press Try again.' + keep
    }
  }
  if (has(text, 'file not found', 'no such file')) {
    return {
      ...base,
      kind: 'file',
      title: `The run stopped${at}: the video file is not where it was.`,
      advice: 'Choose the video again with CHOOSE FILE, then press CUT IT.'
    }
  }
  if (has(text, 'no audio track')) {
    return {
      ...base,
      kind: 'audio',
      title: 'This video has no sound.',
      advice: 'publikclip finds moments in speech. Choose a video with sound.'
    }
  }
  if (has(text, 'timed out', 'timeout', 'connecterror', 'connection', 'network', 'getaddrinfo',
    'name or service', 'nodename nor servname', 'unreachable', 'download failed', 'http 5', /HTTP Error 5\d\d/,
    'server disconnected', 'readerror',
    'could not be found in huggingface' /* whisperx says this for every failed download of its word timing model */)) {
    return {
      ...base,
      kind: 'network',
      title: `The run stopped${at}: a download or an online call did not finish.`,
      advice: 'Check that this computer is online, then press Try again.' + keep
    }
  }
  return {
    ...base,
    kind: 'other',
    title: `The run stopped${at} because of an error in publikclip.`,
    advice: 'Press Try again.' + keep +
      ' If it stops at the same step again, press Report a Bug at the top right and paste the details below.'
  }
}

/**
 * An error for the page "Report a Bug": what the app tried, and the type of the error or its HTTP code.
 * Never the error's own text: it can hold the name or the link of the video.
 */
export function errorLine(what: string, raw: string): string {
  const type = /\b(?:[A-Z]\w*(?:Error|Exception)|HTTP (?:Error )?\d{3})\b/.exec(raw)?.[0]
  return type ? `${what} (${type})` : what
}

/** The stage that was running when a run stopped: the last one that started and did not finish. */
export function liveStage(stages: Record<string, { fraction: number }>): string | null {
  let last: string | null = null
  for (const name of STAGE_ORDER) {
    const st = stages[name]
    if (st && st.fraction < 1) last = name
  }
  return last
}

/* ---------- time ---------- */

/**
 * Minutes for one run, from measured runs on computers with no graphics chip
 * (blind test: a 6-minute video took 22 to 31 minutes the first time, model
 * downloads included). Low: 2 min per video minute + 5; high: 4 per minute + 10.
 */
export function runMinutes(videoSec: number): [number, number] {
  const m = Math.max(1, videoSec / 60)
  const round5 = (x: number) => Math.max(5, Math.round(x / 5) * 5)
  return [round5(2 * m + 5), round5(4 * m + 10)]
}

export function fmtDuration(totalMin: number): string {
  if (totalMin < 60) return `${totalMin} minutes`
  const h = Math.floor(totalMin / 60)
  const m = totalMin % 60
  return m ? `${h} h ${m} min` : `${h} h`
}

/** "About 15 to 35 minutes for this 6-minute video." */
export function runTimeLine(videoSec: number): string {
  const [lo, hi] = runMinutes(videoSec)
  const vid = Math.max(1, Math.round(videoSec / 60))
  return `About ${lo} to ${fmtDuration(hi)} for this ${vid}-minute video on this computer.`
}

export const PER_MINUTE_NOTE = 'A run takes about 2 to 4 minutes for each minute of video.'
export const FIRST_RUN_NOTE =
  PER_MINUTE_NOTE + ' The first run also downloads about 5 GB of models, one time.'

/** "4 min 05 s" */
export function fmtElapsed(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000))
  const m = Math.floor(s / 60)
  return m ? `${m} min ${String(s % 60).padStart(2, '0')} s` : `${s} s`
}

/* ---------- cost ---------- */

/**
 * publik's price for publik-vision, the model every scoring call uses
 * (publik repo lib/publik-api/pricing/sheet.ts: the alias's Google-list row;
 * 2027-01-01 is the published step-up). Micros of a dollar per 1M tokens.
 */
export const PUBLIK_VISION_PRICES = [
  { from: Date.parse('2026-09-19T00:00:00Z'), inputPer1m: 750_000, outputPer1m: 3_750_000 },
  { from: Date.parse('2027-01-01T00:00:00Z'), inputPer1m: 1_500_000, outputPer1m: 7_500_000 }
]

/**
 * Real cost of scoring one video at the first price row, from publik's usage
 * rows for the blind-test account (Dec 2026): $0.126 to $0.161 for a 6-minute
 * video, about 27 calls (7 text calls for up to 35 moments, 12 vision calls
 * with 5 to 12 frames each, music calls). The cost does not grow with the
 * video's length: the number of moments is capped (scoring/stage.py,
 * candidates/windows.py MAX_CANDIDATES). Micros of a dollar.
 */
export const VIDEO_COST = { low: 126_000, high: 161_000 }

/**
 * publik holds up to this much balance while one vision call works, and
 * charges the real cost when it ends. A run needs the whole job's cost plus
 * one hold free, or the last vision call fails with "balance too low".
 */
export const VISION_HOLD = 51_000

export function priceAt(nowMs: number) {
  let row = PUBLIK_VISION_PRICES[0]
  for (const r of PUBLIK_VISION_PRICES) if (nowMs >= r.from) row = r
  return row
}

/** Price in force at `nowMs` relative to the row VIDEO_COST was measured at. */
const priceFactor = (nowMs: number) =>
  priceAt(nowMs).inputPer1m / PUBLIK_VISION_PRICES[0].inputPer1m

/** [low, high] micros of a dollar for scoring one video at the price in force at `nowMs`. */
export function videoCostMicros(nowMs: number): [number, number] {
  const f = priceFactor(nowMs)
  return [VIDEO_COST.low * f, VIDEO_COST.high * f]
}

/** Balance a run needs before it starts: the whole job's high end plus one vision hold. */
export function runNeedsMicros(nowMs: number): number {
  return (VIDEO_COST.high + VISION_HOLD) * priceFactor(nowMs)
}

const cents = (micros: number, up: boolean) => {
  const c = micros / 10_000
  return (up ? Math.ceil(c - 1e-9) : Math.round(c)) / 100
}

/** "$0.22" */
export function runNeedsLine(nowMs: number): string {
  return `$${cents(runNeedsMicros(nowMs), true).toFixed(2)}`
}

/** "$0.05" */
export function holdLine(nowMs: number): string {
  return `$${cents(VISION_HOLD * priceFactor(nowMs), false).toFixed(2)}`
}

/** "about $0.13 to $0.17" */
export function videoCostLine(nowMs: number): string {
  const [lo, hi] = videoCostMicros(nowMs)
  return `about $${cents(lo, false).toFixed(2)} to $${cents(hi, true).toFixed(2)}`
}
