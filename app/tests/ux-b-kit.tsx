// Shared test helper for UX50 to UX70 screen tests.
// Uses the real App from its start with only the Tauri desktop bridge replaced.
import { createHash } from 'node:crypto'
import { act, screen, within } from '@testing-library/react'
import {
  NO_BOT,
  deferred,
  dialog,
  flush,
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
import type {
  CaptionAnswer,
  JobResults,
  JobSummary,
  MarketplaceCampaign,
  MarketplaceConnection,
  ProfitProfile,
  ProfitRankingItem
} from '../src/types'
import type { RawStatus } from '../src/desk/types'
import type { EditContext, EditState } from '../src/editor/types'

export {
  NO_BOT,
  deferred,
  dialog,
  flush,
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
}

export function atMinutesAgo(minutes: number) {
  return new Date(Date.now() - minutes * 60_000).toISOString()
}

/** Deterministic PRNG (mulberry32) for seeded random action-order model tests. */
export function makeRng(seed: number) {
  let a = seed >>> 0
  return () => {
    a |= 0
    a = (a + 0x6d2b79f5) | 0
    let t = Math.imul(a ^ (a >>> 15), 1 | a)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

export async function goTab(user: { click: (el: Element) => Promise<void> }, name: string) {
  const btn = tab(name)
  if (!btn) throw new Error(`No navigation tab named "${name}"`)
  await user.click(btn)
  await settle(40)
}

export interface UxBBridgeOpts {
  profit?: {
    enabled?: boolean
    profile?: ProfitProfile
    ranking?: ProfitRankingItem[]
  }
  connections?: MarketplaceConnection[]
  marketplaceCampaigns?: MarketplaceCampaign[]
  marketplaceEarnings?: Record<string, unknown>
  captions?: Record<string, Partial<CaptionAnswer>>
  appeals?: {
    items?: Record<string, unknown>[]
    settings?: { mode: 'auto' | 'ask' | 'off'; about: string }
    counts?: Record<string, number>
  }
  jobs?: JobSummary[]
  jobResults?: Record<string, JobResults>
  editContexts?: Record<string, EditContext>
  igStatus?: { connected: boolean; username?: string }
  igOverview?: Record<string, unknown>
}

export function makeDefaultEditState(overrides: Partial<EditState> = {}): EditState {
  return {
    start: 10,
    end: 35,
    caption_preset: 'classic',
    camera_mode: 'auto',
    remove_dead_space: false,
    disabled_cuts: [],
    overlays: [],
    audio: [],
    headline: { text: '', enabled: false, start: 0, end: 3 },
    ...overrides
  }
}

export function fakeRenderSha256(renderedPath: string, renderedEditHash?: string | null): string {
  return createHash('sha256')
    .update(`${renderedPath}:${renderedEditHash ?? ''}`)
    .digest('hex')
}

export function makeEditContext(overrides: Partial<EditContext> = {}): EditContext {
  return {
    ok: true,
    window: { start: 0, end: 60 },
    media_path: '/tmp/made-up/source.mp4',
    probe: { width: 1920, height: 1080 },
    trajectory: null,
    edit: makeDefaultEditState(),
    words: [
      { word: 'Hello', start: 10.5, end: 11.0, speaker: 0 },
      { word: 'world', start: 11.1, end: 11.8, speaker: 0 }
    ],
    rms: [0.2, 0.5, 0.3, 0.6],
    rms_grid: 0.5,
    events: [],
    auto_cuts: [],
    run_caption_preset: 'classic',
    has_saved_edit: false,
    rendered_path: '/tmp/made-up/clips/clip_01.mp4',
    edit_hash: 'hash-v1',
    rendered_edit_hash: 'hash-v1',
    render_current: true,
    ...overrides
  }
}

export function makeAppealItem(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    submission_id: 'sub-1',
    cr_submission_id: 'cr-1',
    post_id: 101,
    campaign_id: 'camp-1',
    campaign_title: 'Made Up Founder Show',
    account_id: 'acc1',
    platform: 'youtube',
    clip_title: 'Three second opening hook',
    post_url: 'https://youtube.com/shorts/ZZZ000111AA',
    rejection_note: 'Views flagged as unusual',
    category: 'views',
    rejected_at: atMinutesAgo(600),
    deadline_at: new Date(Date.now() + 20 * 86_400_000).toISOString(),
    deadline_passed: false,
    days_left: 20,
    org_verified: false,
    case_id: null,
    state: 'needs_review',
    verdict: 'strong',
    reasons: ['Studio analytics shows 88% organic Shorts feed traffic.'],
    risks: [],
    missing: [],
    next_time: '',
    draft: 'All views came organically from the YouTube Shorts feed as shown in the attached Studio report.',
    draft_max_chars: 500,
    files: [
      {
        path: '/tmp/made-up/appeals/sub-1/studio.pdf',
        name: 'studio.pdf',
        kind: 'pdf',
        size_bytes: 24_000,
        exists: true
      }
    ],
    send_attempted_at: null,
    sent_at: null,
    outcome: null,
    outcome_reason: null,
    outcome_at: null,
    already_tried: false,
    can_send: true,
    can_skip: true,
    first_appeal: true,
    change: null,
    ...overrides
  }
}

export function makeBaseDesk(overrides: Partial<RawStatus> = {}): RawStatus {
  return {
    time: atMinutesAgo(2),
    paused: false,
    loop: { alive: true },
    earnings: {
      paid_usd: 12.5,
      est_usd: 8.0,
      views: 4200,
      views_with_warmups: 4200,
      posts: 2,
      tracked: 2,
      last_tracked: atMinutesAgo(3)
    },
    posts_today: { acc1: 1 },
    post_plan: [{ account: 'acc1', platform: 'youtube', active: true }],
    posts: [],
    recent_posts: [],
    stored_clips: [],
    accounts: [{ account: 'acc1', platform: 'youtube', handle: 'Made Up Channel', posts: 2, views: 4200, views_read: 2 }],
    campaigns: [],
    sources: {},
    expected: [],
    blocks: [],
    muted: [],
    needs_you: [],
    errors: [],
    ...overrides
  }
}

export function installUxBBridge(fake: any, opts: UxBBridgeOpts = {}) {
  installUxBridge(fake)

  const profitState = {
    enabled: opts.profit?.enabled ?? true,
    profile: (opts.profit?.profile ?? 'max') as ProfitProfile,
    profiles: ['max', 'steady', 'bold', 'wins'] as ProfitProfile[],
    ranking: (opts.profit?.ranking ?? []).map(r => ({ ...r }))
  }

  let connections: MarketplaceConnection[] = (opts.connections ?? [
    { marketplace: 'contentrewards', status: 'connected', last_checked_at: atMinutesAgo(30) },
    { marketplace: 'clipster', status: 'connected', last_checked_at: atMinutesAgo(30) },
    { marketplace: 'vyro', status: 'connected', last_checked_at: atMinutesAgo(30) }
  ]).map(c => ({ ...c }))

  const mktCampaigns: MarketplaceCampaign[] = (opts.marketplaceCampaigns ?? []).map(c => ({ ...c }))

  const captionsStore: Record<string, CaptionAnswer> = {}
  for (const [id, partial] of Object.entries(opts.captions ?? {})) {
    captionsStore[id] = {
      clip_id: id,
      platform: 'youtube',
      exact: true,
      title: 'Made up clip title',
      caption: 'Made up clip caption',
      title_limit: 100,
      caption_limit: 2200,
      caption_limits: { youtube: 5000, instagram: 2200, tiktok: 2200 },
      ad_label: '#ad',
      problems: [],
      ...partial
    }
  }

  const appealItems: Record<string, unknown>[] = (opts.appeals?.items ?? []).map(i => ({ ...i }))
  const appealSettings = { mode: 'ask' as const, about: '', ...(opts.appeals?.settings ?? {}) }
  const jobsStore: JobSummary[] = (opts.jobs ?? []).map(j => ({ ...j }))
  const jobResultsStore: Record<string, JobResults> = { ...(opts.jobResults ?? {}) }
  const editContextsStore: Record<string, EditContext> = { ...(opts.editContexts ?? {}) }

  // Event dispatcher for Tauri listen/emit
  const callbacks = new Map<number, (payload: unknown) => void>()
  const eventMap = new Map<string, number[]>()
  let cbSeq = 10_000
  const tauri = (window as any).__TAURI_INTERNALS__
  const origInvoke = tauri.invoke
  tauri.transformCallback = (cb: (payload: unknown) => void) => {
    const id = ++cbSeq
    callbacks.set(id, cb)
    return id
  }
  tauri.unregisterCallback = (id: number) => {
    callbacks.delete(id)
  }
  const emitTauriEvent = async (eventName: string, payload: unknown) => {
    const ids = eventMap.get(eventName) ?? []
    await act(async () => {
      for (const id of ids) {
        callbacks.get(id)?.({ event: eventName, payload })
      }
    })
  }

  // Intercept commands that fake.js hardcodes before fake.answers (research_tool, research_status)
  // Also clone JSON responses for desk_read / status like real Tauri IPC serialization does.
  tauri.invoke = async (cmd: string, args?: any) => {
    if (cmd === 'plugin:event|listen') {
      const id = args?.handler as number
      const ev = String(args?.event ?? '')
      eventMap.set(ev, [...(eventMap.get(ev) ?? []), id])
      return id
    }
    if (cmd === 'plugin:event|unlisten') {
      const id = args?.eventId as number
      const ev = String(args?.event ?? '')
      eventMap.set(ev, (eventMap.get(ev) ?? []).filter(x => x !== id))
      return null
    }
    if (cmd === 'research_tool' && 'research_tool' in fake.answers) {
      fake.other.push({ cmd, args })
      const handler = fake.answers.research_tool
      return typeof handler === 'function' ? handler(args) : handler
    }
    if (cmd === 'research_status' && 'research_status' in fake.answers) {
      fake.other.push({ cmd, args })
      const handler = fake.answers.research_status
      return typeof handler === 'function' ? handler(args) : handler
    }
    const res = await origInvoke(cmd, args)
    if (cmd === 'desk_read' && res && typeof res === 'object') {
      return JSON.parse(JSON.stringify(res))
    }
    return res
  }

  // Campaigns & Profit verbs
  fake.answers['profit-get'] = () => ({
    ok: true,
    enabled: profitState.enabled,
    profile: profitState.profile,
    profiles: [...profitState.profiles],
    ranking: profitState.ranking.map(r => ({ ...r }))
  })
  fake.answers['profit-set'] = (fl: Record<string, string>) => {
    if (fl.profile) profitState.profile = fl.profile as ProfitProfile
    if (fl.enabled !== undefined) profitState.enabled = fl.enabled === 'true'
    return {
      ok: true,
      enabled: profitState.enabled,
      profile: profitState.profile,
      profiles: [...profitState.profiles]
    }
  }
  fake.answers['campaign-set'] = (fl: Record<string, string>) => {
    const key = fl.id
    const action = fl.action
    const desk = fake.state.desk as RawStatus | null
    if (desk?.campaigns) {
      for (const c of desk.campaigns) {
        if (c.key === key || c.id === key) {
          if (action === 'skip') {
            c.paused = true
            c.paused_why = 'Skipped by hand'
            c.status = 'paused'
          } else if (action === 'work') {
            c.paused = false
            c.paused_why = null
            c.status = 'joined'
          }
        }
      }
    }
    return { ok: true, id: key, action }
  }
  fake.answers['campaign-joined'] = (fl: Record<string, string>) => {
    const key = fl.id
    const desk = fake.state.desk as RawStatus | null
    if (desk?.campaigns) {
      for (const c of desk.campaigns) {
        if (c.key === key || c.id === key) {
          c.status = 'joined'
        }
      }
    }
    for (const r of profitState.ranking) {
      if (r.key === key || r.id === key) r.joined = true
    }
    return { ok: true, id: key, key, source: 'clipster', status: 'joined', already_joined: false }
  }

  // Clips verbs
  fake.answers['clip-set'] = (fl: Record<string, string>) => {
    const id = fl.id
    const action = fl.action
    const desk = fake.state.desk as RawStatus | null
    if (desk?.stored_clips) {
      for (const sc of desk.stored_clips) {
        if (sc.clip_id === id) {
          if (action === 'approve' || action === 'post_next') {
            sc.state = 'ready'
            sc.why = null
            sc.why_code = null
          } else if (action === 'hold') {
            sc.state = 'held'
            sc.why = 'Held by hand.'
            sc.why_code = null
          } else if (action === 'retry') {
            sc.state = 'ready'
            sc.why = null
            sc.why_code = null
          } else if (action === 'drop') {
            sc.state = 'unpostable'
          }
        }
      }
    }
    if (desk?.posts && action === 'retry') {
      desk.posts = desk.posts.filter(p => !(p.clip_id === id && p.status === 'failed'))
      if (desk.recent_posts) {
        desk.recent_posts = desk.recent_posts.filter(p => !(p.clip_id === id && p.status === 'failed'))
      }
      if (desk.stored_clips && !desk.stored_clips.some(sc => sc.clip_id === id)) {
        desk.stored_clips.push({
          clip_id: id,
          title: 'Retried clip',
          account: 'acc1',
          platform: 'youtube',
          state: 'ready',
          why: null,
          why_code: null
        })
      }
    }
    return { ok: true, clip_id: id, action, state: action === 'hold' ? 'held' : 'ready' }
  }

  let queuedSeq = 0
  fake.answers['clip-queue'] = (fl: Record<string, string>) => {
    const clipId = `queued_${++queuedSeq}`
    const acc = fake.state.accounts.find((a: any) => a.id === fl.account)
    const desk = fake.state.desk as RawStatus | null
    if (desk) {
      desk.stored_clips = [
        ...(desk.stored_clips ?? []),
        {
          clip_id: clipId,
          title: fl.title || 'Queued Studio clip',
          account: fl.account,
          platform: acc?.platform ?? 'youtube',
          campaign_key: fl.campaign ?? null,
          state: 'ready',
          editable: true
        }
      ]
    }
    return {
      ok: true,
      clip_id: clipId,
      account: fl.account,
      platform: acc?.platform ?? 'youtube',
      campaign_id: null,
      campaign_key: fl.campaign ?? null,
      title: fl.title || 'Queued Studio clip',
      path: fl.file,
      state: 'ready',
      unpaid: !fl.campaign
    }
  }

  fake.answers['clip-job'] = (fl: Record<string, string>) => ({
    ok: true,
    job_id: 'job_1',
    clip_index: 0,
    path: `/tmp/made-up/${fl.id}.mp4`
  })

  fake.answers['caption-get'] = (fl: Record<string, string>) => {
    const entry = captionsStore[fl.id] ?? {
      clip_id: fl.id,
      platform: 'youtube',
      exact: true,
      title: 'Initial clip title',
      caption: 'Initial clip caption',
      title_limit: 100,
      caption_limit: 2200,
      caption_limits: { youtube: 5000, instagram: 2200, tiktok: 2200 },
      ad_label: '#ad',
      problems: []
    }
    captionsStore[fl.id] = entry
    return { ok: true, ...entry }
  }

  fake.answers['caption-set'] = (fl: Record<string, string>) => {
    const prev = captionsStore[fl.id] ?? {
      clip_id: fl.id,
      platform: 'youtube',
      exact: true,
      title: '',
      caption: '',
      title_limit: 100,
      caption_limit: 2200,
      caption_limits: { youtube: 5000, instagram: 2200, tiktok: 2200 },
      ad_label: '#ad',
      problems: []
    }
    const next: CaptionAnswer = fl.clear
      ? { ...prev, title: '', caption: '' }
      : { ...prev, title: fl.title ?? prev.title, caption: fl.caption ?? prev.caption }
    captionsStore[fl.id] = next
    return { ok: true, ...next }
  }

  fake.answers['post-now'] = (fl: Record<string, string>) => ({
    ok: true,
    clip_id: fl.clip,
    account_id: fl.account,
    action: 'post-now',
    dry_run: Boolean(fl['dry-run']),
    post_id: 901,
    url: 'https://youtube.com/shorts/POSTED901',
    result: { posted: true }
  })

  // Appeals verbs
  const buildAppealsPayload = () => {
    const waiting = appealItems.filter(x => x.state === 'needs_review' || x.state === 'ready').length
    const sent = appealItems.filter(x => x.state === 'sent' || x.state === 'sending' || x.state === 'send_uncertain').length
    const won = appealItems.filter(x => x.state === 'won').length
    const lost = appealItems.filter(x => x.state === 'lost').length
    const skipped = appealItems.filter(x => x.state === 'skipped').length
    const not_worth = appealItems.filter(x => x.state === 'do_not_appeal').length
    return {
      ok: true,
      settings: { ...appealSettings },
      total: appealItems.length,
      total_sent: sent + won + lost,
      sent_today: 0,
      max_per_day: 2,
      counts: { waiting, sent, won, lost, skipped, not_worth, ...(opts.appeals?.counts ?? {}) },
      items: appealItems.map(i => ({ ...i })),
      changes: []
    }
  }
  fake.answers['appeals-list'] = () => buildAppealsPayload()
  fake.answers['appeal-show'] = (fl: Record<string, string>) => {
    const found = appealItems.find(i => i.submission_id === fl.id)
    if (!found) return { ok: false, code: 'not_found', error: 'Appeal not found.' }
    return { ok: true, appeal: { ...found }, item: { ...found } }
  }
  fake.answers['appeal-draft-set'] = (fl: Record<string, string>) => {
    const found = appealItems.find(i => i.submission_id === fl.id)
    if (!found) return { ok: false, code: 'not_found', error: 'Appeal not found.' }
    const maxChars = typeof found.draft_max_chars === 'number' ? found.draft_max_chars : 500
    const txt = fl.text ?? ''
    if (!txt.trim()) return { ok: false, code: 'empty_draft', error: 'Draft cannot be empty.' }
    if (txt.length > maxChars) return { ok: false, code: 'draft_too_long', error: `Draft exceeds ${maxChars} characters.` }
    found.draft = txt
    return { ok: true, appeal: { ...found }, max_chars: maxChars }
  }
  fake.answers['appeal-send'] = (fl: Record<string, string>) => {
    const found = appealItems.find(i => i.submission_id === fl.id)
    if (!found) return { ok: false, code: 'not_found', error: 'Appeal not found.' }
    if (found.already_tried || found.state === 'sent') {
      return { ok: false, code: 'already_sent', error: 'This appeal was already sent.' }
    }
    found.state = 'sent'
    found.already_tried = true
    found.can_send = false
    found.sent_at = new Date().toISOString()
    return { ok: true, appeal: { ...found }, item: { ...found } }
  }
  fake.answers['appeal-skip'] = (fl: Record<string, string>) => {
    const found = appealItems.find(i => i.submission_id === fl.id)
    if (!found) return { ok: false, code: 'not_found', error: 'Appeal not found.' }
    found.state = 'skipped'
    found.can_send = false
    found.can_skip = false
    return { ok: true, appeal: { ...found }, item: { ...found } }
  }

  // Marketplace & Research commands
  fake.answers['research_tool'] = (args: { args?: string[] }) => {
    const argv = args?.args ?? []
    if (argv[0] === 'connections') {
      return { ok: true, connections: connections.map(c => ({ ...c })) }
    }
    return { ok: true, last_run: null, cooldowns: [], suggestions: [] }
  }
  fake.answers['marketplace_campaigns'] = () => ({
    ok: true,
    counts: {
      total: mktCampaigns.length,
      contentrewards: mktCampaigns.filter(c => c.source === 'contentrewards').length,
      clipster: mktCampaigns.filter(c => c.source === 'clipster').length,
      vyro: mktCampaigns.filter(c => c.source === 'vyro').length,
      beast_games: 0
    },
    campaigns: mktCampaigns.map(c => ({ ...c }))
  })
  fake.answers['marketplace_scout'] = () => ({
    ok: true,
    counts: { total: mktCampaigns.length, contentrewards: 0, clipster: 0, vyro: 0, beast_games: 0 },
    campaigns: mktCampaigns.map(c => ({ ...c }))
  })
  fake.answers['marketplace_sync'] = () => ({
    ok: true,
    synced: 1,
    results: {}
  })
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
    submissions: [],
    ...(opts.marketplaceEarnings ?? {})
  })
  fake.answers['ig_status'] = () => opts.igStatus ?? { connected: false }
  fake.answers['ig_tool'] = (args: { args?: string[] }) => {
    const sub = args?.args?.[0]
    if (sub === 'overview') {
      return (
        opts.igOverview ?? {
          connected: Boolean(opts.igStatus?.connected),
          username: opts.igStatus?.username ?? null,
          last_synced_at: null,
          linked: [],
          unlinked: [],
          clip_library: [],
          report: { pairs: 0, ready: false },
          calibration: {
            active: { version: 1, constants: {} },
            history: [],
            qualifying_outcomes: 0,
            recomputable_outcomes: 0,
            threshold: 10
          }
        }
      )
    }
    if (sub === 'sync') {
      return { ok: true, fetched: 3, matched: 1, updated: 1, calibration_ran: false }
    }
    return { ok: true }
  }

  // Studio / Review / ClipEditor commands
  fake.answers['list_job_dirs'] = () => jobsStore.map(j => ({ ...j }))
  fake.answers['job_results'] = (args: { jobId: string }) => {
    const found = jobResultsStore[args?.jobId]
    if (!found) throw new Error(`Job ${args?.jobId} not found`)
    return found
  }
  fake.answers['edit_tool'] = (args: { args?: string[] }) => {
    const argv = args?.args ?? []
    if (argv[0] === 'context') {
      const key = `${argv[1]}:${argv[2]}`
      const base = editContextsStore[key] ?? editContextsStore[argv[1]] ?? makeEditContext()
      const ctx: EditContext = { ...base }
      if (argv.includes('--render-sha256') && ctx.render_current !== false && ctx.rendered_path) {
        ctx.render_sha256 =
          ctx.render_sha256 ?? fakeRenderSha256(ctx.rendered_path, ctx.rendered_edit_hash)
      } else {
        delete ctx.render_sha256
      }
      return ctx
    }
    return { ok: true }
  }
  fake.answers['save_clip_edits'] = (args: { jobId: string; edits: Record<string, EditState> }) => {
    for (const [idx, edit] of Object.entries(args?.edits ?? {})) {
      const key = `${args.jobId}:${idx}`
      const cur = editContextsStore[key]
      if (cur) {
        cur.edit = { ...edit }
        cur.has_saved_edit = true
        cur.edit_hash = `hash-${Date.now()}`
        cur.render_current = false
        delete cur.render_sha256
      }
    }
    return null
  }
  fake.answers['run_edit_render'] = () => null
  fake.answers['export_clip'] = (args: { path: string; title: string }) =>
    `/tmp/Downloads/${args?.title || 'clip'}.mp4`

  return {
    profitState,
    setConnections: (next: MarketplaceConnection[]) => {
      connections = next.map(c => ({ ...c }))
    },
    captionsStore,
    appealItems,
    jobsStore,
    jobResultsStore,
    editContextsStore,
    emitTauriEvent
  }
}
