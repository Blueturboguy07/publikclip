// Stateful stand-in bot helper for ux-c-* complete control persistence and model tests.
// Built strictly on tests/au/kit.tsx and tests/ux-kit.tsx without touching product code.
import {
  NO_BOT,
  deferred,
  dialog,
  header,
  home,
  installUxBridge,
  open,
  press,
  rows,
  rowOf,
  settle,
  stubClipboard,
  tab,
  text,
  toggle,
  withAccounts
} from './ux-kit'

export {
  NO_BOT,
  deferred,
  dialog,
  header,
  home,
  open,
  press,
  rows,
  rowOf,
  settle,
  stubClipboard,
  tab,
  text,
  toggle,
  withAccounts
}

export interface StatefulLimits {
  posting_start_hour: number
  posting_end_hour: number
  paid_per_day: number
  min_gap_minutes: number
  disk_cap_gb: number
  hold_new_clips: boolean
}

export interface StatefulStore {
  limits: StatefulLimits
  ranges: {
    posting_start_hour: { min: number; max: number }
    posting_end_hour: { min: number; max: number }
    paid_per_day: { min: number; max: number; step: number }
    min_gap_minutes: { min: number; max: number; step: number }
    disk_cap_gb: { min: number; max: number; step: number }
    posting_hours: { format: string; min_hour: number; max_hour: number }
    hold_new_clips: { type: 'boolean' }
  }
  appeals: { mode: 'ask' | 'auto' | 'off'; about: string }
  keys: {
    gemini: string | null
    pexels: string | null
    freesound: string | null
    jamendo: string | null
  }
  clean: { file_count: number; freed_bytes: number }
}

export function initialStore(overrides: Partial<{
  limits: Partial<StatefulLimits>
  appeals: Partial<{ mode: 'ask' | 'auto' | 'off'; about: string }>
  keys: Partial<StatefulStore['keys']>
  clean: Partial<StatefulStore['clean']>
}> = {}): StatefulStore {
  return {
    limits: {
      posting_start_hour: 9,
      posting_end_hour: 22,
      paid_per_day: 3,
      min_gap_minutes: 45,
      disk_cap_gb: 20,
      hold_new_clips: false,
      ...(overrides.limits ?? {})
    },
    ranges: {
      posting_hours: { format: 'HH:MM-HH:MM', min_hour: 0, max_hour: 23 },
      posting_start_hour: { min: 0, max: 23 },
      posting_end_hour: { min: 1, max: 24 },
      paid_per_day: { min: 1, max: 10, step: 1 },
      min_gap_minutes: { min: 15, max: 360, step: 5 },
      disk_cap_gb: { min: 5, max: 500, step: 1 },
      hold_new_clips: { type: 'boolean' }
    },
    appeals: {
      mode: 'ask',
      about: 'Hand-edited clips with voiceover',
      ...(overrides.appeals ?? {})
    },
    keys: {
      gemini: null,
      pexels: null,
      freesound: null,
      jamendo: null,
      ...(overrides.keys ?? {})
    },
    clean: {
      file_count: 14,
      freed_bytes: 524_288_000,
      ...(overrides.clean ?? {})
    }
  }
}

export function installStatefulUxBridge(
  fake: any,
  overrides: Parameters<typeof initialStore>[0] = {}
): StatefulStore {
  installUxBridge(fake)
  const store = initialStore(overrides)

  const formatHours = (l: StatefulLimits) =>
    `${String(l.posting_start_hour).padStart(2, '0')}:00-${String(l.posting_end_hour).padStart(2, '0')}:00`

  const limitsPayload = () => ({
    ok: true,
    posting_hours: formatHours(store.limits),
    ...store.limits,
    ranges: store.ranges,
    limits: {
      ...store.limits,
      ranges: store.ranges
    }
  })

  fake.answers['limits-get'] = () => limitsPayload()

  fake.answers['limits-set'] = (fl: Record<string, string>) => {
    const next: StatefulLimits = { ...store.limits }
    if (fl['posting-hours'] !== undefined) {
      const m = fl['posting-hours'].match(/^(\d{1,2}):\d{2}-(\d{1,2}):\d{2}$/)
      if (m) {
        next.posting_start_hour = Number(m[1])
        next.posting_end_hour = Number(m[2])
      }
    }
    if (fl['posting-start-hour'] !== undefined) next.posting_start_hour = Number(fl['posting-start-hour'])
    if (fl['posting-end-hour'] !== undefined) next.posting_end_hour = Number(fl['posting-end-hour'])
    if (fl['paid-per-day'] !== undefined) next.paid_per_day = Number(fl['paid-per-day'])
    if (fl['min-gap-minutes'] !== undefined) next.min_gap_minutes = Number(fl['min-gap-minutes'])
    if (fl['disk-cap-gb'] !== undefined) next.disk_cap_gb = Number(fl['disk-cap-gb'])
    if (fl['hold-new-clips'] !== undefined) next.hold_new_clips = fl['hold-new-clips'] === 'true'
    store.limits = next
    return limitsPayload()
  }

  fake.answers['appeals-list'] = () => ({
    ok: true,
    settings: { mode: store.appeals.mode, about: store.appeals.about },
    total: 0,
    total_sent: 0,
    sent_today: 0,
    max_per_day: 1,
    counts: { waiting: 0, sent: 0, won: 0, lost: 0, skipped: 0, not_worth: 0 },
    items: [],
    changes: [],
    snapshot: {
      counts: { waits_for_you: 0, sent: 0, won: 0, lost: 0, skipped: 0 },
      settings: { mode: store.appeals.mode, about: store.appeals.about },
      waiting: [],
      recent: [],
      changes: []
    }
  })

  fake.answers['appeals-settings-set'] = (fl: Record<string, string>) => {
    if (fl.mode === 'ask' || fl.mode === 'auto' || fl.mode === 'off') {
      store.appeals.mode = fl.mode
    }
    if (fl.about !== undefined) {
      store.appeals.about = fl.about
    }
    return {
      ok: true,
      settings: { mode: store.appeals.mode, about: store.appeals.about }
    }
  }

  fake.answers['save_gemini_key'] = (args: { key?: string }) => {
    store.keys.gemini = args?.key ?? ''
    fake.state.setup.has_gemini_key = Boolean(store.keys.gemini)
    return true
  }
  fake.answers['save_pexels_key'] = (args: { key?: string }) => {
    store.keys.pexels = args?.key ?? ''
    return true
  }
  fake.answers['save_freesound_key'] = (args: { key?: string }) => {
    store.keys.freesound = args?.key ?? ''
    return true
  }
  fake.answers['save_jamendo_key'] = (args: { key?: string }) => {
    store.keys.jamendo = args?.key ?? ''
    return true
  }
  fake.answers['audio_keys_status'] = () => ({
    has_freesound_key: Boolean(store.keys.freesound),
    has_jamendo_key: Boolean(store.keys.jamendo)
  })
  fake.answers['get_setup_state'] = () => ({
    ...fake.state.setup,
    has_gemini_key: Boolean(store.keys.gemini || fake.state.setup.has_gemini_key),
    has_pexels_key: Boolean(store.keys.pexels)
  })

  fake.answers['clean-preview'] = () => ({
    ok: true,
    dry_run: true,
    file_count: store.clean.file_count,
    freed_bytes: store.clean.freed_bytes,
    files: store.clean.file_count,
    bytes: store.clean.freed_bytes,
    summary: `${store.clean.file_count} files`,
    errors: []
  })
  fake.answers['clean-run'] = () => {
    const freed = store.clean.freed_bytes
    const count = store.clean.file_count
    store.clean = { file_count: 0, freed_bytes: 0 }
    return {
      ok: true,
      dry_run: false,
      file_count: count,
      freed_bytes: freed,
      removed_files: count,
      errors: []
    }
  }

  return store
}

export function topDialog(): HTMLElement | undefined {
  return [...document.querySelectorAll<HTMLElement>('dialog[open]')].at(-1)
}

export function controlSignature(el: Element): string {
  const html = el as HTMLInputElement
  const tag = el.tagName.toLowerCase()
  const type = html.getAttribute('type') ?? ''
  const role = el.getAttribute('role') ?? ''
  const aria = (el.getAttribute('aria-label') ?? '').trim()
  const placeholder = (html.getAttribute('placeholder') ?? '').trim()
  const labelFor = html.id ? document.querySelector(`label[for="${html.id}"]`)?.textContent?.trim() ?? '' : ''
  const closestLabel = html.closest('label')?.textContent?.trim() ?? ''
  const textContent = tag === 'button' ? (el.textContent ?? '').replace(/\s+/g, ' ').trim() : ''
  const name = aria || labelFor || closestLabel || placeholder || textContent
  return `${tag}${type ? `[${type}]` : ''}${role ? `{${role}}` : ''}:${name}`
}

export function collectControls(root: Element): string[] {
  const els = [...root.querySelectorAll('input, select, textarea, button, [role="switch"], [role="checkbox"], [role="radio"]')]
  return els.map(controlSignature)
}
