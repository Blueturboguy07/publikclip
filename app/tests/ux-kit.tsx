// Shared test helper for UX1 to UX18 screen tests.
// Uses the real App with the fake Tauri desktop bridge from tests/au/kit.tsx.
import { act, screen, within } from '@testing-library/react'
import { vi } from 'vitest'
import {
  NO_BOT,
  dialog,
  header,
  home,
  open,
  press,
  rows,
  rowOf,
  settle,
  tab,
  text,
  toggle,
  withAccounts
} from './au/kit'

export { NO_BOT, dialog, header, home, open, press, rows, rowOf, settle, tab, text, toggle, withAccounts }

export function deferred<T = any>() {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

export interface UxFakeDefaults {
  limits?: {
    posting_start_hour: number
    posting_end_hour: number
    paid_per_day: number
    min_gap_minutes: number
    disk_cap_gb: number
    hold_new_clips: boolean
    ranges: {
      posting_start_hour: { min: number; max: number }
      posting_end_hour: { min: number; max: number }
      paid_per_day: { min: number; max: number }
      min_gap_minutes: { min: number; max: number }
      disk_cap_gb: { min: number; max: number }
    }
  }
  adlabel?: {
    with_label: number
    without_label: number
    unknown: number
    total?: number
    by_platform?: Record<string, { with_label: number; without_label: number; unknown: number }>
    running?: boolean
    pid?: number | null
    limit_max?: number
  }
  cleanPreview?: {
    dry_run?: boolean
    file_count: number
    freed_bytes: number
    files?: number
    bytes?: number
    summary?: string
    errors?: string[]
  }
  update?: {
    current: string
    latest: string | null
    update_available: boolean
    url: string
  }
  next?: Record<string, unknown>
}

export function defaultLimits() {
  return {
    posting_hours: '09:00-22:00',
    posting_start_hour: 9,
    posting_end_hour: 22,
    paid_per_day: 3,
    min_gap_minutes: 45,
    disk_cap_gb: 20,
    hold_new_clips: false,
    ranges: {
      posting_hours: { format: 'HH:MM-HH:MM', min_hour: 0, max_hour: 23 },
      posting_start_hour: { min: 0, max: 23 },
      posting_end_hour: { min: 1, max: 24 },
      paid_per_day: { min: 1, max: 10, step: 1 },
      min_gap_minutes: { min: 15, max: 360, step: 5 },
      disk_cap_gb: { min: 5, max: 500, step: 1 },
      hold_new_clips: { type: 'boolean' as const }
    }
  }
}

export function installUxBridge(fake: any, opts: UxFakeDefaults = {}) {
  const limitsState = {
    ...defaultLimits(),
    ...(opts.limits ?? {})
  }
  const adlabelState = {
    with_label: 12,
    without_label: 4,
    unknown: 1,
    total: 17,
    by_platform: {
      youtube: { with_label: 8, without_label: 2, unknown: 0 },
      instagram: { with_label: 4, without_label: 2, unknown: 1 }
    },
    running: false,
    pid: null,
    limit_max: 25,
    ...(opts.adlabel ?? {})
  }
  const cleanPreviewState = {
    dry_run: true,
    file_count: 14,
    freed_bytes: 524_288_000, // 500 MB
    files: 14,
    bytes: 524_288_000,
    summary: '14 temporary files (500 MB)',
    errors: [],
    ...(opts.cleanPreview ?? {})
  }
  const updateState = opts.update ?? {
    current: '0.3.0',
    latest: '0.3.0',
    update_available: false,
    url: ''
  }

  // Bot pause / resume state tracked on fake.state.bot
  if (typeof fake.state.bot.paused_by_hand !== 'boolean') {
    fake.state.bot.paused_by_hand = false
  }

  fake.answers['bot-pause'] = () => {
    fake.state.bot.paused_by_hand = true
    return { ok: true, paused_by_hand: true }
  }
  fake.answers['bot-resume'] = () => {
    fake.state.bot.paused_by_hand = false
    return { ok: true, paused_by_hand: false }
  }
  fake.answers['bot-start'] = () => {
    fake.state.bot.running = true
    fake.state.bot.pid = 7331
    fake.state.bot.paused_by_hand = false
    return { ok: true, running: true, pid: 7331 }
  }
  fake.answers['bot-stop'] = () => {
    fake.state.bot.running = false
    fake.state.bot.pid = null
    fake.state.bot.paused_by_hand = false
    return { ok: true, running: false, pid: null }
  }
  fake.answers['account-resume'] = (fl: Record<string, string>) => {
    const id = fl.id
    const acc = fake.state.accounts.find((a: any) => a.id === id)
    if (acc) {
      acc.state = 'connected'
      acc.state_why = null
    }
    return { ok: true, account: id }
  }
  fake.answers['limits-get'] = () => ({
    ok: true,
    ...limitsState,
    limits: { ...limitsState }
  })
  fake.answers['limits-set'] = (fl: Record<string, string>) => {
    if (fl['paid-per-day'] !== undefined) {
      const v = Number(fl['paid-per-day'])
      if (Number.isNaN(v) || v < limitsState.ranges.paid_per_day.min || v > limitsState.ranges.paid_per_day.max) {
        return {
          ok: false,
          code: 'out_of_range',
          error: `paid_per_day must be between ${limitsState.ranges.paid_per_day.min} and ${limitsState.ranges.paid_per_day.max}.`
        }
      }
    }
    if (fl['min-gap-minutes'] !== undefined) {
      const v = Number(fl['min-gap-minutes'])
      if (Number.isNaN(v) || v < limitsState.ranges.min_gap_minutes.min || v > limitsState.ranges.min_gap_minutes.max) {
        return {
          ok: false,
          code: 'out_of_range',
          error: `min_gap_minutes must be between ${limitsState.ranges.min_gap_minutes.min} and ${limitsState.ranges.min_gap_minutes.max}.`
        }
      }
    }
    if (fl['disk-cap-gb'] !== undefined) {
      const v = Number(fl['disk-cap-gb'])
      if (Number.isNaN(v) || v < limitsState.ranges.disk_cap_gb.min || v > limitsState.ranges.disk_cap_gb.max) {
        return {
          ok: false,
          code: 'out_of_range',
          error: `disk_cap_gb must be between ${limitsState.ranges.disk_cap_gb.min} and ${limitsState.ranges.disk_cap_gb.max}.`
        }
      }
    }
    if (fl['posting-hours']) {
      limitsState.posting_hours = fl['posting-hours']
      const m = /^(\d{1,2}):\d{2}-(\d{1,2}):\d{2}$/.exec(fl['posting-hours'])
      if (m) {
        limitsState.posting_start_hour = Number(m[1])
        limitsState.posting_end_hour = Number(m[2])
      }
    }
    if (fl['paid-per-day'] !== undefined) limitsState.paid_per_day = Number(fl['paid-per-day'])
    if (fl['min-gap-minutes'] !== undefined) limitsState.min_gap_minutes = Number(fl['min-gap-minutes'])
    if (fl['disk-cap-gb'] !== undefined) limitsState.disk_cap_gb = Number(fl['disk-cap-gb'])
    if (fl['hold-new-clips'] !== undefined) limitsState.hold_new_clips = fl['hold-new-clips'] === 'true'
    return { ok: true, ...limitsState, limits: { ...limitsState } }
  }
  fake.answers['adlabel-status'] = () => ({ ok: true, ...adlabelState })
  fake.answers['adlabel-fix'] = (fl: Record<string, string>) => ({
    ok: true,
    started: true,
    queued: adlabelState.without_label,
    limit: fl.limit ? Number(fl.limit) : adlabelState.without_label
  })
  fake.answers['clean-preview'] = () => ({ ok: true, ...cleanPreviewState })
  fake.answers['clean-run'] = () => ({
    ok: true,
    dry_run: false,
    file_count: cleanPreviewState.file_count,
    freed_bytes: cleanPreviewState.freed_bytes,
    removed_files: cleanPreviewState.file_count,
    errors: []
  })
  fake.answers['wipe'] = (fl: Record<string, string>) => {
    if (fl.confirm !== 'DELETE') {
      return { ok: false, code: 'bad_confirm', error: 'Type DELETE to confirm.' }
    }
    return {
      ok: true,
      deleted: true,
      bot_stopped: true,
      removed: ['~/.publikclip/jobs', '~/.publikclip/autoclip'],
      removed_count: 2,
      stayed: [
        { path: '~/Downloads', reason: 'Your exported clips in Downloads stayed untouched.' },
        { path: '~/Movies/original.mp4', reason: 'Original source videos stayed untouched.' }
      ],
      stayed_count: 2
    }
  }
  fake.answers['appeals-list'] = () => ({
    ok: true,
    snapshot: {
      counts: { waits_for_you: 0, sent: 0, won: 0, lost: 0, skipped: 0 },
      settings: { mode: 'ask', about: '' },
      waiting: [],
      recent: [],
      changes: []
    }
  })
  fake.answers['appeals-settings-set'] = (fl: Record<string, string>) => ({
    ok: true,
    settings: { mode: fl.mode ?? 'ask', about: fl.about ?? '' }
  })
  fake.answers['next'] = () => ({
    ok: true,
    stage: 'connect_account',
    human_required: true,
    commands: ['autoclip app account-signin-start --platform youtube', 'autoclip app status'],
    next_step: 'Connect your first YouTube, Instagram, or TikTok account.',
    ...(opts.next ?? {})
  })
  fake.answers['account-guide'] = () => ({
    ok: true,
    guides: [
      {
        platform: 'youtube',
        title: 'YouTube',
        signup_url: 'https://www.youtube.com/create_channel',
        steps: [
          { title: 'Create a Google account', detail: 'Sign up at Google.' },
          { title: 'Create a YouTube channel', detail: 'Open YouTube Studio.' },
          { title: 'Return and connect', detail: 'Click YouTube here to sign in.' }
        ],
        warmup_note: 'New channels warm up over 7 days with lower daily limits.'
      },
      {
        platform: 'instagram',
        title: 'Instagram',
        signup_url: 'https://www.instagram.com/accounts/emailsignup/',
        steps: [
          { title: 'Create an Instagram account', detail: 'Sign up on Instagram.' },
          { title: 'Switch to Professional', detail: 'Choose Creator or Business.' },
          { title: 'Return and connect', detail: 'Click Instagram here to sign in.' }
        ],
        warmup_note: 'New accounts warm up over 7 days before full daily posting.'
      },
      {
        platform: 'tiktok',
        title: 'TikTok',
        signup_url: 'https://www.tiktok.com/signup',
        steps: [
          { title: 'Create a TikTok account', detail: 'Sign up on TikTok.' },
          { title: 'Complete your profile', detail: 'Add a handle and photo.' },
          { title: 'Return and connect', detail: 'Click TikTok here to sign in.' }
        ],
        warmup_note: 'New TikTok accounts warm up over 7 days.'
      }
    ]
  })

  fake.answers['check_update'] = () => ({ ...updateState })
  fake.answers['business_context_tool'] = (args: { args?: string[] }) => {
    const argv = args?.args ?? []
    if (argv[0] === 'list') return { ok: true, sources: fake.state._bcSources ?? [] }
    if (argv[0] === 'add' || argv[0] === 'read') {
      const inputIdx = argv.indexOf('--input')
      const input = inputIdx >= 0 ? argv[inputIdx + 1] : (argv[1] ?? 'https://example.com')
      const src = {
        id: `bc_${Date.now()}`,
        kind: input.startsWith('@') ? 'instagram' : 'website',
        input,
        url: input.startsWith('@') ? `https://instagram.com/${input.slice(1)}` : input,
        handle: input.startsWith('@') ? input : null,
        name: input,
        summary: 'Made-up summary for test source.',
        posts_count: 0,
        best_post: null,
        fetched_at: Date.now()
      }
      fake.state._bcSources = [...(fake.state._bcSources ?? []), src]
      return { ok: true, source: src, sources: fake.state._bcSources }
    }
    return { ok: true, sources: fake.state._bcSources ?? [] }
  }
  fake.answers['plugin:opener|open_url'] = () => null
  fake.answers['marketplace_earnings'] = () => ({
    ok: true,
    total: 0,
    approved: 0,
    paid: 0,
    pending: 0,
    rejected: 0,
    accrued_gross_usd: 0,
    accrued_net_usd: 0,
    paid_usd: 0,
    by_marketplace: {},
    submissions: []
  })
  fake.answers['marketplace_campaigns'] = () => ({
    ok: true,
    counts: { total: 0, contentrewards: 0, clipster: 0, vyro: 0, beast_games: 0 },
    campaigns: []
  })
  fake.answers['ig_status'] = () => ({ connected: false })
  fake.answers['audio_keys_status'] = () => ({ has_freesound_key: false, has_jamendo_key: false })

  return { limitsState, adlabelState, cleanPreviewState, updateState }
}

export function stubClipboard() {
  const writeText = vi.fn(async (_text: string) => {})
  Object.defineProperty(navigator, 'clipboard', {
    value: { writeText },
    configurable: true
  })
  return writeText
}

export async function flush(ms = 40) {
  await act(async () => {
    await new Promise(r => setTimeout(r, ms))
  })
}

export function settingsGear() {
  return screen.getAllByRole('button', { name: /^settings$/i })
}

export function openSettingsDialog() {
  const d = dialog()
  if (!d) throw new Error('Expected Settings dialog to be open')
  return d
}
