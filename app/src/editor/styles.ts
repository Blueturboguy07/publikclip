/**
 * Engine-supported style definitions for this branch.
 *
 * Caption preset IDs MUST match `PRESETS` in
 * `pipeline/publikclip_pipeline/captions/ass.py` (ED1).
 * Camera mode IDs MUST match `CameraSettings.speaker_change` in
 * `pipeline/publikclip_pipeline/config.py`.
 * Overlay animation IDs MUST match `Overlay.animation` in
 * `pipeline/publikclip_pipeline/edits/timeline.py`.
 */

export interface CaptionPresetInfo {
  id: string
  label: string
  fontFamily: string
  fontWeight: number
  sampleSize: number
  condensed?: boolean
  uppercase: boolean
  primaryColor: string
  activeColor: string
  outlinePx: number
  maxWords: number
  note: string
}

export const ENGINE_CAPTION_PRESETS: readonly CaptionPresetInfo[] = [
  {
    id: 'classic',
    label: 'Classic',
    fontFamily: 'var(--body)',
    fontWeight: 700,
    sampleSize: 16,
    uppercase: false,
    primaryColor: '#ffffff',
    activeColor: '#ffd700',
    outlinePx: 2,
    maxWords: 3,
    note: 'Clean bold, gold active'
  },
  {
    id: 'viral_gold',
    label: 'Viral gold',
    fontFamily: 'var(--display)',
    fontWeight: 400,
    sampleSize: 16,
    uppercase: true,
    primaryColor: '#ffffff',
    activeColor: '#ffe500',
    outlinePx: 3,
    maxWords: 3,
    note: 'Heavy caps, yellow pop'
  },
  {
    id: 'hormozi',
    label: 'Hormozi',
    fontFamily: 'var(--display)',
    fontWeight: 400,
    sampleSize: 16,
    uppercase: true,
    primaryColor: '#ffffff',
    activeColor: '#00ff00',
    outlinePx: 3,
    maxWords: 3,
    note: 'Heavy caps, green active'
  },
  {
    id: 'beast',
    label: 'Beast',
    fontFamily: 'var(--display)',
    fontWeight: 400,
    sampleSize: 17,
    condensed: true,
    uppercase: true,
    primaryColor: '#ffffff',
    activeColor: '#ffe500',
    outlinePx: 3,
    maxWords: 3,
    note: 'Tall caps, yellow active'
  },
  {
    id: 'podcast_clean',
    label: 'Podcast clean',
    fontFamily: 'var(--body)',
    fontWeight: 700,
    sampleSize: 15,
    uppercase: false,
    primaryColor: '#ffffff',
    activeColor: '#ffe500',
    outlinePx: 2,
    maxWords: 3,
    note: 'Medium bold, lower third'
  },
  {
    id: 'gaming_punch',
    label: 'Gaming punch',
    fontFamily: 'var(--display)',
    fontWeight: 400,
    sampleSize: 14,
    uppercase: false,
    primaryColor: '#ffffff',
    activeColor: '#ffe800',
    outlinePx: 2,
    maxWords: 2,
    note: 'Tight 2-word punch'
  },
  {
    id: 'minimal',
    label: 'Minimal',
    fontFamily: 'var(--body)',
    fontWeight: 600,
    sampleSize: 14,
    uppercase: false,
    primaryColor: '#ffffff',
    activeColor: '#ffe500',
    outlinePx: 1,
    maxWords: 3,
    note: 'Compact bold, subtle'
  },
  {
    id: 'karaoke-pop',
    label: 'Karaoke pop',
    fontFamily: 'var(--display)',
    fontWeight: 400,
    sampleSize: 15,
    uppercase: false,
    primaryColor: '#e8e8e8',
    activeColor: '#0095ff',
    outlinePx: 2,
    maxWords: 3,
    note: 'Heavy face, blue active'
  }
] as const

/** The captions the automatic run draws. Not a choice of its own: the clip keeps them until a preset is picked. */
export const HOUSE_CAPTIONS: CaptionPresetInfo = {
  id: 'house',
  label: 'Original',
  fontFamily: "Anton, Impact, 'Arial Narrow', sans-serif",
  fontWeight: 400,
  sampleSize: 18,
  condensed: true,
  uppercase: true,
  primaryColor: '#ffffff',
  activeColor: '#ffffff',
  outlinePx: 3,
  maxWords: 2,
  note: 'The look this clip was made with'
}

export const ENGINE_CAPTION_IDS: readonly string[] = ENGINE_CAPTION_PRESETS.map((p) => p.id)

export function isSupportedCaptionPreset(id: string | null | undefined): boolean {
  return Boolean(id && ENGINE_CAPTION_IDS.includes(id))
}

export function resolveCaptionPreset(id: string | null | undefined): CaptionPresetInfo {
  const found = ENGINE_CAPTION_PRESETS.find((p) => p.id === id)
  return found ?? ENGINE_CAPTION_PRESETS[0]
}

export interface CameraModeInfo {
  id: 'cut' | 'pan' | 'locked'
  label: string
  note: string
}

export const ENGINE_CAMERA_MODES: readonly CameraModeInfo[] = [
  { id: 'cut', label: 'Hard cut', note: 'Cut directly on speaker changes' },
  { id: 'pan', label: 'Smooth pan', note: 'Ease horizontally across speakers' },
  { id: 'locked', label: 'Locked', note: 'Static 9:16 crop on the main speaker' }
] as const

export const ENGINE_OVERLAY_ANIMS: readonly ('none' | 'pop' | 'ping')[] = ['none', 'pop', 'ping']

export interface StudioStageInfo {
  key: string
  label: string
}

export const STUDIO_STAGES: readonly StudioStageInfo[] = [
  { key: 'ingest', label: 'Reading video' },
  { key: 'asr', label: 'Transcribing speech' },
  { key: 'research', label: 'Researching what works' },
  { key: 'diarize', label: 'Finding speakers' },
  { key: 'events', label: 'Listening for reactions' },
  { key: 'candidates', label: 'Finding moments' },
  { key: 'score', label: 'Picking best clips' },
  { key: 'autoclip', label: 'Applying house style' },
  { key: 'camera', label: 'Framing vertical crop' },
  { key: 'render', label: 'Rendering clips' }
] as const

export function stageLabel(key: string): string {
  return STUDIO_STAGES.find((s) => s.key === key)?.label ?? key
}


/**
 * Shared mobile headline geometry matching `pipeline/publikclip_pipeline/captions/ass.py`:
 *   - Starts at 96 px on a 1080×1920 frame and shrinks only when 2 lines do not
 *     fit inside 86% of frame width.
 *   - Never shrinks below 56 px; expands to a 3rd line at 56 px if 2 lines still overflow.
 *   - Center sits at y = 374 / 1920 (19.48%, inside 18-20%) with nothing above 13%.
 */
export const HEADLINE_PLAY_RES_X = 1080
export const HEADLINE_PLAY_RES_Y = 1920
export const HEADLINE_CENTER_Y_PCT = (374 / HEADLINE_PLAY_RES_Y) * 100
export const HEADLINE_MAX_WIDTH_PCT = 86
export const HEADLINE_BASE_SIZE = 96
export const HEADLINE_MIN_SIZE = 56
export const HEADLINE_BOX_PAD = 14
/** libass scales Archivo Black by WinAscent+WinDescent (~1.31 em); CSS font-size is 1 em. */
export const HEADLINE_CSS_FONT_RATIO = 0.78
const HEADLINE_MAX_TEXT_W = 888

const WIDE_CHARS = new Set('WMmw@%&#')
const NARROW_CHARS = new Set("ilI1!|.,':;")
const MED_NARROW_CHARS = new Set('fjrt()[]{}"-/\\')

function estHeadlineWidth(text: string, fontSize: number): number {
  let total = 0
  for (const ch of text) {
    if (ch === ' ' || NARROW_CHARS.has(ch)) total += 0.36
    else if (MED_NARROW_CHARS.has(ch)) total += 0.45
    else if (WIDE_CHARS.has(ch)) total += 0.96
    else if ((ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9')) total += 0.75
    else total += 0.64
  }
  return total * fontSize * HEADLINE_CSS_FONT_RATIO
}

function fitHeadlineLines(words: string[], fontSize: number, maxWidth: number, maxLines: number): string[] | null {
  if (words.length === 0) return []
  for (const w of words) {
    if (estHeadlineWidth(w, fontSize) > maxWidth) return null
  }
  const lines: string[] = []
  let cur = words[0]
  for (let i = 1; i < words.length; i++) {
    const w = words[i]
    const cand = `${cur} ${w}`
    if (estHeadlineWidth(cand, fontSize) <= maxWidth) {
      cur = cand
    } else {
      lines.push(cur)
      cur = w
      if (lines.length >= maxLines) return null
    }
  }
  lines.push(cur)
  if (lines.length > maxLines) return null

  if (lines.length === 2 && words.length >= 3) {
    let bestPair: [string, string] | null = null
    let bestDiff = Infinity
    for (let split = 1; split < words.length; split++) {
      const left = words.slice(0, split).join(' ')
      const right = words.slice(split).join(' ')
      const wl = estHeadlineWidth(left, fontSize)
      const wr = estHeadlineWidth(right, fontSize)
      if (wl <= maxWidth && wr <= maxWidth) {
        const diff = Math.abs(wl - wr)
        if (diff < bestDiff) {
          bestDiff = diff
          bestPair = [left, right]
        }
      }
    }
    if (bestPair) return bestPair
  }
  return lines
}

function hardWrapThree(
  words: string[],
  fontSize: number,
  maxWidth: number
): { lines: string[]; truncated: boolean } {
  const lines: string[] = []
  let cur = ''
  let truncated = false
  for (const w of words) {
    if (lines.length >= 3) {
      truncated = true
      break
    }
    let rem = w
    while (rem && estHeadlineWidth(rem, fontSize) > maxWidth) {
      if (cur) {
        lines.push(cur)
        cur = ''
        if (lines.length >= 3) {
          truncated = true
          break
        }
      }
      let cut = 1
      while (cut < rem.length && estHeadlineWidth(rem.slice(0, cut + 1), fontSize) <= maxWidth) cut++
      lines.push(rem.slice(0, cut))
      rem = rem.slice(cut)
      if (lines.length >= 3) {
        if (rem) truncated = true
        break
      }
    }
    if (!rem) continue
    if (lines.length >= 3) {
      truncated = true
      break
    }
    const cand = cur ? `${cur} ${rem}` : rem
    if (estHeadlineWidth(cand, fontSize) <= maxWidth) {
      cur = cand
    } else {
      if (cur) {
        lines.push(cur)
        if (lines.length >= 3) {
          truncated = true
          cur = ''
          break
        }
      }
      cur = rem
    }
  }
  if (cur) {
    if (lines.length < 3) lines.push(cur)
    else truncated = true
  }
  const out = lines.slice(0, 3)
  if (truncated && out.length > 0) {
    let last = out[out.length - 1]
    while (last && estHeadlineWidth(`${last}...`, fontSize) > maxWidth) {
      last = last.slice(0, -1).trimEnd()
    }
    out[out.length - 1] = last ? `${last}...` : '...'
  }
  return { lines: out, truncated }
}

export function layoutHeadline(text: string): { lines: string[]; fontSize: number; truncated: boolean } {
  const words = text.replace(/\r\n|\r|\n/g, ' ').trim().split(/\s+/).filter(Boolean)
  if (words.length === 0) return { lines: [], fontSize: HEADLINE_BASE_SIZE, truncated: false }

  for (let size = HEADLINE_BASE_SIZE; size >= HEADLINE_MIN_SIZE; size--) {
    const lines = fitHeadlineLines(words, size, HEADLINE_MAX_TEXT_W, 2)
    if (lines) return { lines, fontSize: size, truncated: false }
  }
  const lines3 = fitHeadlineLines(words, HEADLINE_MIN_SIZE, HEADLINE_MAX_TEXT_W, 3)
  if (lines3) return { lines: lines3, fontSize: HEADLINE_MIN_SIZE, truncated: false }
  const wrapped = hardWrapThree(words, HEADLINE_MIN_SIZE, HEADLINE_MAX_TEXT_W)
  return { lines: wrapped.lines, fontSize: HEADLINE_MIN_SIZE, truncated: wrapped.truncated }
}
