/**
 * Rule 5: Real-bot JSON schema and TypeScript type contract tests.
 *
 * Verifies every field the screens read exists in the real bot's answers with the right
 * TypeScript runtime type and valid units, for BOTH:
 *   - an empty fresh temporary home folder, and
 *   - the seeded small-business home folder.
 *
 * Covers: status, campaigns, clips (posts + stored_clips), accounts, appeals, limits, profit,
 * caption-get, adlabel-status, clean-preview, browser-status, and next.
 */
import { afterAll, beforeAll, describe, expect, it } from 'vitest'
import { createTauriBridge } from '../../src/accounts/bridge'
import {
  askBot,
  assertRealHomeUntouched,
  createTempBotHomes,
  snapshotRealHome,
  type RealHomeSnapshot,
  type TempBotHomes
} from './desktop-bridge'
import { seedSmallBusiness, type SeededBusiness } from './seed-business'

const isObj = (v: unknown): v is Record<string, unknown> =>
  typeof v === 'object' && v !== null && !Array.isArray(v)
const isStr = (v: unknown): v is string => typeof v === 'string'
const isOptStr = (v: unknown): boolean => v === null || v === undefined || typeof v === 'string'
const isNum = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v)
const isOptNum = (v: unknown): boolean => v === null || v === undefined || isNum(v)
const isBool = (v: unknown): v is boolean => typeof v === 'boolean'
const isOptBool = (v: unknown): boolean => v === null || v === undefined || typeof v === 'boolean'

function assertStatusEnvelope(res: Record<string, unknown>, expectPopulated: boolean): void {
  expect(res.ok).toBe(true)

  // BotStatus.bot
  expect(isObj(res.bot)).toBe(true)
  const bot = res.bot as Record<string, unknown>
  expect(isBool(bot.installed)).toBe(true)
  expect(isBool(bot.running)).toBe(true)
  expect(bot.pid === null || isNum(bot.pid)).toBe(true)
  expect(isBool(bot.posting_on)).toBe(true)
  expect(isBool(bot.paused_by_hand)).toBe(true)

  expect(isBool(res.paused_by_hand)).toBe(true)
  expect(res.llm === null || ['publik', 'claude', 'gemini', 'ollama'].includes(String(res.llm))).toBe(true)

  // BotStatus.accounts
  expect(Array.isArray(res.accounts)).toBe(true)
  const accounts = res.accounts as Record<string, unknown>[]
  if (expectPopulated) {
    expect(accounts.length).toBe(5)
  } else {
    expect(accounts.length).toBe(0)
  }

  for (const a of accounts) {
    expect(isStr(a.id) && a.id.length > 0).toBe(true)
    expect(['youtube', 'instagram', 'tiktok']).toContain(a.platform)
    expect(isStr(a.handle)).toBe(true)
    expect(['connected', 'sign_in_again', 'paused', 'blocked', 'not_connected', 'wrong_account']).toContain(a.state)
    expect(a.state_why === null || isStr(a.state_why)).toBe(true)
    expect(isBool(a.active)).toBe(true)
    expect(isBool(a.posting)).toBe(true)
    expect(a.posts_today === null || isNum(a.posts_today)).toBe(true)
    expect(a.daily_cap === null || isNum(a.daily_cap)).toBe(true)
    expect(a.views === null || isNum(a.views)).toBe(true)
    expect(a.next_slot_at === null || isStr(a.next_slot_at)).toBe(true)
    expect(a.last_checked_at === null || isStr(a.last_checked_at)).toBe(true)
  }

  // BotStatus.account_warmup
  expect(isObj(res.account_warmup)).toBe(true)
  const warmup = res.account_warmup as Record<string, unknown>
  for (const a of accounts) {
    const w = warmup[String(a.id)]
    expect(isObj(w)).toBe(true)
    if (isObj(w)) {
      expect(w.warmup_day === null || isNum(w.warmup_day)).toBe(true)
      expect(w.warmup_days === null || isNum(w.warmup_days)).toBe(true)
    }
  }

  // BotStatus.appeals_settings
  expect(isObj(res.appeals_settings)).toBe(true)
  const apSet = res.appeals_settings as Record<string, unknown>
  expect(['auto', 'ask', 'off']).toContain(apSet.mode)
  expect(isStr(apSet.about)).toBe(true)

  // BotStatus.desk
  if (!expectPopulated) {
    expect(res.desk === null || isObj(res.desk)).toBe(true)
    return
  }

  expect(isObj(res.desk)).toBe(true)
  const desk = res.desk as Record<string, unknown>
  expect(isStr(desk.time)).toBe(true)
  expect(isBool(desk.paused)).toBe(true)
  expect(isObj(desk.posts_today)).toBe(true)
  expect(Array.isArray(desk.accounts)).toBe(true)
  expect(Array.isArray(desk.campaigns)).toBe(true)
  expect(Array.isArray(desk.posts)).toBe(true)
  expect(Array.isArray(desk.stored_clips)).toBe(true)
  expect(Array.isArray(desk.needs_you)).toBe(true)
  expect(Array.isArray(desk.errors)).toBe(true)
  expect(isObj(desk.money)).toBe(true)
  expect(isObj(desk.clips)).toBe(true)
}

function assertLimitsSchema(res: Record<string, unknown>): void {
  expect(res.ok).toBe(true)
  expect(isStr(res.posting_hours)).toBe(true)
  expect(res.posting_hours).toMatch(/^\d{2}:\d{2}-\d{2}:\d{2}$/)
  expect(isNum(res.paid_per_day)).toBe(true)
  expect(isNum(res.min_gap_minutes)).toBe(true)
  expect(isNum(res.disk_cap_gb)).toBe(true)
  expect(isBool(res.hold_new_clips)).toBe(true)

  // Unit sanity checks (catch seconds-instead-of-minutes or cents-instead-of-dollars mutations)
  expect(res.paid_per_day as number).toBeGreaterThanOrEqual(1)
  expect(res.paid_per_day as number).toBeLessThanOrEqual(2)
  expect(res.min_gap_minutes as number).toBeGreaterThanOrEqual(5)
  expect(res.min_gap_minutes as number).toBeLessThanOrEqual(180)
  expect(res.disk_cap_gb as number).toBeGreaterThanOrEqual(1)
  expect(res.disk_cap_gb as number).toBeLessThanOrEqual(500)

  expect(isObj(res.ranges)).toBe(true)
  const ranges = res.ranges as Record<string, Record<string, unknown>>
  expect(isObj(ranges.posting_hours)).toBe(true)
  expect(isNum(ranges.posting_hours.min_hour)).toBe(true)
  expect(isNum(ranges.posting_hours.max_hour)).toBe(true)
  for (const key of ['paid_per_day', 'min_gap_minutes', 'disk_cap_gb']) {
    expect(isObj(ranges[key])).toBe(true)
    expect(isNum(ranges[key].min)).toBe(true)
    expect(isNum(ranges[key].max)).toBe(true)
  }
}

function assertProfitSchema(res: Record<string, unknown>, expectRanking: boolean): void {
  expect(res.ok).toBe(true)
  expect(isBool(res.enabled)).toBe(true)
  expect(['max', 'steady', 'bold', 'wins']).toContain(res.profile)
  expect(Array.isArray(res.profiles)).toBe(true)
  expect(res.profiles).toEqual(['max', 'steady', 'bold', 'wins'])
  expect(Array.isArray(res.ranking)).toBe(true)
  const ranking = res.ranking as Record<string, unknown>[]
  if (expectRanking) expect(ranking.length).toBeGreaterThan(0)
  for (const r of ranking) {
    // Matches ProfitRankingItem in app/src/types.ts
    expect(isStr(r.key)).toBe(true)
    expect(isStr(r.id)).toBe(true)
    expect(isStr(r.title)).toBe(true)
    expect(r.source === null || isStr(r.source)).toBe(true)
    expect(isBool(r.joined)).toBe(true)
    expect(r.rank === null || isNum(r.rank)).toBe(true)
    expect(r.usd_per_clip === null || isNum(r.usd_per_clip)).toBe(true)
    expect(r.state === null || ['best', 'work', 'try', 'drop', 'unknown'].includes(String(r.state))).toBe(true)
    expect(r.measured === null || isNum(r.measured)).toBe(true)
    expect(isNum(r.needed)).toBe(true)
    expect(isStr(r.reason)).toBe(true)
  }
}

function assertAppealsListSchema(res: Record<string, unknown>, expectItems: boolean): void {
  expect(res.ok).toBe(true)
  expect(isObj(res.settings)).toBe(true)
  const s = res.settings as Record<string, unknown>
  expect(['auto', 'ask', 'off']).toContain(s.mode)
  expect(isStr(s.about)).toBe(true)
  expect(isNum(res.total)).toBe(true)
  expect(isNum(res.total_sent)).toBe(true)
  expect(isNum(res.sent_today)).toBe(true)
  expect(isNum(res.max_per_day)).toBe(true)
  expect(isObj(res.counts)).toBe(true)
  expect(Array.isArray(res.items)).toBe(true)
  expect(Array.isArray(res.changes)).toBe(true)

  const items = res.items as Record<string, unknown>[]
  if (expectItems) {
    expect(items.length).toBeGreaterThanOrEqual(2)
  } else {
    expect(items.length).toBe(0)
  }
  for (const it of items) {
    // Matches AppealItem in app/src/desk/appeals.ts
    expect(isStr(it.submission_id)).toBe(true)
    expect(isOptStr(it.cr_submission_id)).toBe(true)
    expect(isOptNum(it.post_id)).toBe(true)
    expect(isOptStr(it.clip_id)).toBe(true)
    expect(isOptStr(it.campaign_id)).toBe(true)
    expect(isOptStr(it.campaign_title)).toBe(true)
    expect(isOptStr(it.account_id)).toBe(true)
    expect(isOptStr(it.platform)).toBe(true)
    expect(isOptStr(it.clip_title)).toBe(true)
    expect(isOptStr(it.post_url)).toBe(true)
    expect(isOptStr(it.rejection_note)).toBe(true)
    expect(isOptStr(it.category)).toBe(true)
    expect(isOptStr(it.rejected_at)).toBe(true)
    expect(isOptStr(it.deadline_at)).toBe(true)
    expect(isOptNum(it.days_left)).toBe(true)
    expect(isBool(it.deadline_passed)).toBe(true)
    expect(isStr(it.state)).toBe(true)
    expect(isOptStr(it.verdict)).toBe(true)
    expect(Array.isArray(it.reasons)).toBe(true)
    expect(Array.isArray(it.risks)).toBe(true)
    expect(Array.isArray(it.missing)).toBe(true)
    expect(isStr(it.next_time)).toBe(true)
    expect(isStr(it.draft)).toBe(true)
    expect(isNum(it.draft_len)).toBe(true)
    expect(isOptNum(it.draft_max_chars)).toBe(true)
    expect(isOptStr(it.send_block_reason)).toBe(true)
    expect(isOptStr(it.file_problem)).toBe(true)
    expect(Array.isArray(it.files)).toBe(true)
    expect(isBool(it.already_tried)).toBe(true)
    expect(isBool(it.can_send)).toBe(true)
    expect(isBool(it.can_skip)).toBe(true)
    for (const f of it.files as Record<string, unknown>[]) {
      expect(isStr(f.kind)).toBe(true)
      expect(isStr(f.path)).toBe(true)
      expect(isStr(f.name)).toBe(true)
      expect(isNum(f.size_bytes)).toBe(true)
      expect(isBool(f.exists)).toBe(true)
    }
  }
}

describe('wire schema: real bot JSON answers match TypeScript types (empty and populated home)', () => {
  let beforeSnap: RealHomeSnapshot
  let emptyHomes: TempBotHomes
  let biz: SeededBusiness

  beforeAll(() => {
    beforeSnap = snapshotRealHome()
    emptyHomes = createTempBotHomes('publikclip-wire-empty-')
    biz = seedSmallBusiness()
  }, 30_000)

  afterAll(() => {
    emptyHomes?.cleanup()
    biz?.homes.cleanup()
    assertRealHomeUntouched(beforeSnap)
  })

  it('empty home folder returns valid TypeScript shapes for status, limits, profit, appeals, adlabel, clean, browser, next', async () => {
    const st = (await askBot(emptyHomes, 'status')).json
    assertStatusEnvelope(st, false)

    const lim = (await askBot(emptyHomes, 'limits-get')).json
    assertLimitsSchema(lim)

    const prof = (await askBot(emptyHomes, 'profit-get')).json
    assertProfitSchema(prof, false)

    const ap = (await askBot(emptyHomes, 'appeals-list')).json
    assertAppealsListSchema(ap, false)

    const ad = (await askBot(emptyHomes, 'adlabel-status')).json
    expect(ad.ok).toBe(true)
    expect(isNum(ad.with_label)).toBe(true)
    expect(isNum(ad.without_label)).toBe(true)
    expect(isNum(ad.unknown)).toBe(true)
    expect(isNum(ad.total)).toBe(true)
    expect(isObj(ad.by_platform)).toBe(true)
    expect(isBool(ad.running)).toBe(true)
    expect(ad.pid === null || isNum(ad.pid)).toBe(true)
    expect(isNum(ad.limit_max)).toBe(true)

    const cl = (await askBot(emptyHomes, 'clean-preview')).json
    expect(cl.ok).toBe(true)
    expect(cl.dry_run).toBe(true)
    expect(isNum(cl.file_count)).toBe(true)
    expect(isNum(cl.freed_bytes)).toBe(true)
    expect(Array.isArray(cl.errors)).toBe(true)

    const br = (await askBot(emptyHomes, 'browser-status')).json
    expect(br.ok).toBe(true)
    expect(isBool(br.ready)).toBe(true)
    expect(br.kind === null || ['chrome', 'msedge', 'chromium', 'custom'].includes(String(br.kind))).toBe(true)
    expect(isOptStr(br.label)).toBe(true)
    expect(isOptStr(br.executable)).toBe(true)
    expect(isBool(br.needs_download)).toBe(true)
    expect(isBool(br.headless_checks)).toBe(true)
    expect(isStr(br.visible_window_reason)).toBe(true)
    expect(isStr(br.visible_window_note)).toBe(true)

    const nx = (await askBot(emptyHomes, 'next')).json
    expect(nx.ok).toBe(true)
    expect(isStr(nx.summary)).toBe(true)
    expect(Array.isArray(nx.commands)).toBe(true)
  })

  it('populated small business returns all fields screens read for status, accounts, campaigns, clips, appeals, limits, profit, caption', async () => {
    const st = (await askBot(biz.homes, 'status')).json
    assertStatusEnvelope(st, true)

    // Verify all 3 platforms and distinct account states exist
    const accts = st.accounts as Record<string, unknown>[]
    expect(new Set(accts.map((a) => a.platform))).toEqual(new Set(['youtube', 'instagram', 'tiktok']))
    expect(new Set(accts.map((a) => a.state))).toEqual(new Set(['connected', 'sign_in_again', 'blocked', 'paused']))

    const desk = st.desk as Record<string, unknown>

    // Campaigns schema (RawCampaign in src/desk/types.ts)
    const campaigns = desk.campaigns as Record<string, unknown>[]
    expect(campaigns.length).toBeGreaterThanOrEqual(4)
    for (const c of campaigns) {
      expect(isStr(c.key) || isStr(c.id)).toBe(true)
      expect(isOptStr(c.title)).toBe(true)
      expect(isOptStr(c.source)).toBe(true)
      expect(isOptStr(c.status)).toBe(true)
      expect(isOptStr(c.url)).toBe(true)
      expect(c.platforms === undefined || c.platforms === null || Array.isArray(c.platforms)).toBe(true)
      expect(isOptNum(c.min_views)).toBe(true)
      expect(isOptBool(c.paused)).toBe(true)
    }

    // Posts schema (RawPost in src/desk/types.ts) including paid USD unit check and unknown amounts
    const posts = desk.posts as Record<string, unknown>[]
    expect(posts.length).toBeGreaterThanOrEqual(6)
    for (const p of posts) {
      expect(isOptStr(p.clip_id)).toBe(true)
      expect(isOptStr(p.account)).toBe(true)
      expect(isOptStr(p.platform)).toBe(true)
      expect(isOptStr(p.status)).toBe(true)
      expect(isOptStr(p.url)).toBe(true)
      expect(isOptNum(p.views)).toBe(true)
      expect(isOptNum(p.paid_usd)).toBe(true)
      expect(isOptNum(p.net_usd)).toBe(true)
      expect(isOptNum(p.est_usd)).toBe(true)
      expect(isOptNum(p.est_payable_usd)).toBe(true)
      expect(isOptBool(p.unpaid)).toBe(true)
      expect(isOptStr(p.market_status)).toBe(true)
      expect(isOptStr(p.rejection_note)).toBe(true)
      expect(isOptStr(p.ad_label)).toBe(true)
    }
    const paidPost = posts.find((p) => p.clip_id === biz.clips.posted_paid)
    expect(paidPost).toBeDefined()
    // Unit check: $24.50 in USD dollars, not 2450 cents
    expect(paidPost?.paid_usd).toBe(24.5)
    const unknownPost = posts.find((p) => p.clip_id === biz.clips.posted_unknown)
    expect(unknownPost).toBeDefined()
    expect(unknownPost?.paid_usd === null || unknownPost?.paid_usd === undefined).toBe(true)
    expect(unknownPost?.net_usd === null || unknownPost?.net_usd === undefined).toBe(true)
    const unpaidPost = posts.find((p) => p.clip_id === biz.clips.unpaid_posted)
    expect(unpaidPost?.unpaid).toBe(true)

    // Stored clips schema (RawStored in src/desk/types.ts)
    const stored = desk.stored_clips as Record<string, unknown>[]
    expect(stored.length).toBeGreaterThanOrEqual(5)
    for (const s of stored) {
      expect(isStr(s.clip_id)).toBe(true)
      expect(isOptStr(s.title)).toBe(true)
      expect(isOptStr(s.account)).toBe(true)
      expect(isOptStr(s.platform)).toBe(true)
      expect(['ready', 'held', 'blocked']).toContain(s.state)
      expect(isOptStr(s.why)).toBe(true)
      expect(isOptBool(s.editable)).toBe(true)
      expect(isOptStr(s.job_id)).toBe(true)
      expect(isOptNum(s.clip_index)).toBe(true)
      expect(isOptStr(s.ad_label)).toBe(true)
    }
    const editableClip = stored.find((s) => s.clip_id === biz.clips.ready_editable)
    expect(editableClip?.editable).toBe(true)
    expect(editableClip?.state).toBe('ready')
    const heldClip = stored.find((s) => s.clip_id === biz.clips.held)
    expect(heldClip?.state).toBe('held')

    // Limits, profit, appeals, appeal-show, caption-get, clip-job
    assertLimitsSchema((await askBot(biz.homes, 'limits-get')).json)
    assertProfitSchema((await askBot(biz.homes, 'profit-get')).json, true)
    assertAppealsListSchema((await askBot(biz.homes, 'appeals-list')).json, true)

    const apShow = (await askBot(biz.homes, 'appeal-show', ['--id', biz.appeals.waiting_1])).json
    expect(apShow.ok).toBe(true)
    expect(isObj(apShow.appeal)).toBe(true)
    expect((apShow.appeal as Record<string, unknown>).submission_id).toBe(biz.appeals.waiting_1)

    const cap = (await askBot(biz.homes, 'caption-get', ['--id', biz.clips.ready_editable])).json
    expect(cap.ok).toBe(true)
    expect(cap.clip_id).toBe(biz.clips.ready_editable)
    expect(isStr(cap.platform)).toBe(true)
    expect(isBool(cap.exact)).toBe(true)
    expect(isStr(cap.title)).toBe(true)
    expect(isStr(cap.caption)).toBe(true)
    expect(isNum(cap.title_limit)).toBe(true)
    expect(isNum(cap.caption_limit)).toBe(true)
    expect(isObj(cap.caption_limits)).toBe(true)
    expect(cap.ad_label === null || isStr(cap.ad_label)).toBe(true)
    expect(Array.isArray(cap.problems)).toBe(true)

    const cj = (await askBot(biz.homes, 'clip-job', ['--id', biz.clips.ready_editable])).json
    expect(cj.ok).toBe(true)
    expect(cj.job_id).toBe('job-wire-1')
    expect(cj.clip_index).toBe(0)
    expect(isStr(cj.path)).toBe(true)
  })

  it('UX73: real createTauriBridge().botNext() parses real bot next commands into commands[].cmd strings', async () => {
    const nx = (await askBot(emptyHomes, 'next')).json
    expect(nx.ok).toBe(true)
    const rawCmds = nx.commands as Array<{ cmd: string; description?: string; human_required?: boolean }>
    expect(rawCmds.length).toBeGreaterThan(0)
    const expectedCmds = rawCmds.map((c) => c.cmd)

    const fakeCli = `${emptyHomes.root}/autoclip.sh`
    const prevWindow = (globalThis as Record<string, unknown>).window
    ;(globalThis as Record<string, unknown>).window = {
      __TAURI_INTERNALS__: {
        invoke: async (cmd: string, payload?: { verb?: string; args?: string[] }) => {
          if (cmd === 'bot_app' && payload?.verb === 'next') {
            return { ...nx, cli: fakeCli }
          }
          throw new Error(`Unexpected Tauri invoke in botNext test: ${cmd}`)
        }
      }
    }
    try {
      const bridge = createTauriBridge()
      expect(bridge.botNext).toBeDefined()
      const res = await bridge.botNext!()
      expect(res.ok).toBe(true)
      if (res.ok) {
        expect(res.commands).toEqual(expectedCmds)
        for (const entry of res.commands) {
          expect(entry).not.toContain('[object Object]')
        }
        expect(res.cli).toBe(fakeCli)
      }
    } finally {
      if (prevWindow === undefined) {
        delete (globalThis as Record<string, unknown>).window
      } else {
        ;(globalThis as Record<string, unknown>).window = prevWindow
      }
    }
  })
})
