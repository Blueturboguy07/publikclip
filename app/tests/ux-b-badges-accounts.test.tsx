// @vitest-environment jsdom
// Point 2: Exact ad_label badges for every kind of clip
// (posted, ready, waiting, held, blocked) in the clip's details,
// for all four values (none, hashtag, platform switch, missing) plus unknown values.
// Point 3: Send to bot with 3 connected accounts, choosing the 2nd and 3rd accounts,
// from the card menu and from the clip detail sheet, then a different clip afterwards.
import { cleanup, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  atMinutesAgo,
  dialog,
  fakeRenderSha256,
  goTab,
  installUxBBridge,
  makeBaseDesk,
  open,
  settle,
  text,
  withAccounts
} from './ux-b-kit'
import type { JobResults, JobSummary } from '../src/types'
import type { RawPost, RawStored } from '../src/desk/types'
import { card, cardNames, closeDetails, openDetails, openMenu } from './cards'

afterEach(cleanup)

type AdVal = 'none' | 'hashtag' | 'platform switch' | 'missing' | null | string

const ALL_FIVE_VALUES: { key: string; title: string; val: AdVal }[] = [
  { key: 'v_none', title: 'Neutral Item One', val: 'none' },
  { key: 'v_hash', title: 'Neutral Item Two', val: 'hashtag' },
  { key: 'v_sw', title: 'Neutral Item Three', val: 'platform switch' },
  { key: 'v_miss', title: 'Neutral Item Four', val: 'missing' },
  { key: 'v_unk', title: 'Neutral Item Five', val: null },
  { key: 'v_bogus', title: 'Neutral Item Six', val: 'unrecognised_label' }
]

/** Find the exact ad-label badge element inside a single row (never matching title or another row). */
function rowAdBadge(row: HTMLElement): HTMLElement | null {
  return (
    row.querySelector<HTMLElement>('[class*="ux-ad"], [class*="ad-badge"], [class*="ad_label"], [data-ad-label]') ??
    [...row.querySelectorAll<HTMLElement>('span, small')].find(el => {
      if (el.closest('strong')) return false
      const t = (el.textContent ?? '').trim()
      return /^(#ad|ad label|paid label|platform switch|missing ad label|no ad label|ad:)/i.test(t)
    }) ??
    null
  )
}

function assertExactRowBadge(row: HTMLElement, val: AdVal, label: string) {
  const badge = rowAdBadge(row)
  if (val === 'hashtag') {
    expect(badge, `${label}: expected exact hashtag badge`).toBeTruthy()
    expect((badge!.textContent ?? '').trim(), `${label}: hashtag badge text`).toMatch(/#ad|hashtag/i)
  } else if (val === 'platform switch') {
    expect(badge, `${label}: expected exact platform switch badge`).toBeTruthy()
    expect((badge!.textContent ?? '').trim(), `${label}: platform switch badge text`).toMatch(/platform switch|paid switch|paid label/i)
  } else if (val === 'missing') {
    expect(badge, `${label}: expected exact missing badge`).toBeTruthy()
    expect((badge!.textContent ?? '').trim(), `${label}: missing badge text`).toMatch(/missing|no ad label/i)
  } else if (val === 'none') {
    // "none" (no ad disclosure required) renders no ad-label badge on the row
    expect(badge, `${label}: none ad_label must not render an ad badge on row`).toBeNull()
  } else if (val === null || val === undefined) {
    // Absent / null ad_label: must NOT render a badge at all
    expect(badge, `${label}: null ad_label must not render a badge`).toBeNull()
  } else {
    // Unrecognised future string value: shows the literal unknown value honestly, never misclassified as one of the 4
    expect(badge, `${label}: unrecognised ad_label badge`).toBeTruthy()
    expect((badge!.textContent ?? '').trim(), `${label}: unrecognised text`).toContain(String(val))
    expect((badge!.textContent ?? '').trim()).not.toMatch(/missing|platform switch|#ad|hashtag/i)
  }
}

/** View details of one card, then the badge a person finds there. */
async function adInDetails(user: any, title: string, val: AdVal, label: string, posted = false) {
  const d = await openDetails(user, title)
  if (posted) {
    expect(rowAdBadge(d), `${label}: nothing before "Clip information"`).toBeNull()
    const menu = within(d).queryByRole('button', { name: /^More actions for / })
    if (menu) await user.click(menu)
    const item = within(d).queryByRole('menuitem', { name: 'Clip information' })
    if (val === 'none' || val === null) expect(item, `${label}: no information to show`).toBeNull()
    else {
      expect(item, `${label}: "Clip information" in the menu`).toBeTruthy()
      await user.click(item!)
      await settle(30)
    }
  }
  assertExactRowBadge(d, val, label)
  await closeDetails(user)
  expect(dialog()).toBeNull()
}

async function openClipsWith(opts: {
  posts?: RawPost[]
  stored?: RawStored[]
  accounts?: any[]
  jobs?: JobSummary[]
  jobResults?: Record<string, JobResults>
  igOverview?: Record<string, unknown>
}) {
  const accounts = opts.accounts ?? [
    { id: 'acc1', platform: 'youtube', handle: 'First Channel', state: 'connected', posting: true }
  ]
  const run = await open({}, fake => {
    withAccounts(accounts)(fake)
    fake.state.desk = makeBaseDesk({
      posts: opts.posts ?? [],
      recent_posts: opts.posts ?? [],
      stored_clips: opts.stored ?? [],
      accounts: accounts.map(a => ({
        account: a.id,
        platform: a.platform,
        handle: a.handle,
        posts: (opts.posts ?? []).filter(p => p.account === a.id).length,
        views: 1500,
        views_read: (opts.posts ?? []).filter(p => p.account === a.id).length
      }))
    })
    installUxBBridge(fake, {
      jobs: opts.jobs ?? [],
      jobResults: opts.jobResults ?? {},
      igOverview: opts.igOverview
    })
  })
  await goTab(run.user, 'Clips')
  await settle(60)
  return run
}

describe('Point 2: Exact ad_label badges on every kind of row and in the clip detail sheet', () => {
  it('shows the exact ad_label badge for POSTED clips for all four values and unknown, in their details', async () => {
    const posts: RawPost[] = ALL_FIVE_VALUES.map((v, idx) => ({
      id: 100 + idx,
      clip_id: `posted_${v.key}`,
      title: v.title,
      account: 'acc1',
      platform: 'youtube',
      campaign: 'Made Up Sponsor',
      url: `https://youtube.com/shorts/pst${idx}0000000`,
      status: 'posted',
      submission: 'submitted',
      posted_at: atMinutesAgo(60 + idx * 10),
      views: 1000 + idx * 100,
      ad_label: v.val as any
    }))

    const { user } = await openClipsWith({ posts })

    expect(cardNames().sort()).toEqual(ALL_FIVE_VALUES.map(v => v.title).sort())
    for (const v of ALL_FIVE_VALUES) await adInDetails(user, v.title, v.val, `posted/${String(v.val)}`, true)
  })

  it('shows the exact ad_label badge for READY stored clips for all four values and unknown', async () => {
    const stored: RawStored[] = ALL_FIVE_VALUES.map(v => ({
      clip_id: `ready_${v.key}`,
      title: v.title,
      account: 'acc1',
      platform: 'youtube',
      campaign: 'Made Up Sponsor',
      state: 'ready',
      ad_label: v.val as any
    }))
    const { user } = await openClipsWith({ stored })
    for (const v of ALL_FIVE_VALUES) await adInDetails(user, v.title, v.val, `ready/${String(v.val)}`)
  })

  it('shows the exact ad_label badge for WAITING stored clips for all four values and unknown', async () => {
    const stored: RawStored[] = ALL_FIVE_VALUES.map((v, idx) => ({
      clip_id: `wait_${v.key}`,
      title: v.title,
      account: 'acc1',
      platform: 'youtube',
      campaign: 'Made Up Sponsor',
      state: 'held',
      why: 'Good clip, waits for its slot.',
      why_code: 'waits_for_slot',
      held_at: atMinutesAgo(20 + idx),
      ad_label: v.val as any
    }))
    const { user } = await openClipsWith({ stored })
    for (const v of ALL_FIVE_VALUES) await adInDetails(user, v.title, v.val, `waiting/${String(v.val)}`)
  })

  it('shows the exact ad_label badge for HELD stored clips for all four values and unknown', async () => {
    const stored: RawStored[] = ALL_FIVE_VALUES.map((v, idx) => ({
      clip_id: `held_${v.key}`,
      title: v.title,
      account: 'acc1',
      platform: 'youtube',
      campaign: 'Made Up Sponsor',
      state: 'held',
      why: 'Held by hand.',
      why_code: null,
      held_at: atMinutesAgo(30 + idx),
      ad_label: v.val as any
    }))
    const { user } = await openClipsWith({ stored })
    for (const v of ALL_FIVE_VALUES) await adInDetails(user, v.title, v.val, `held/${String(v.val)}`)
  })

  it('shows the exact ad_label badge for BLOCKED stored clips for all four values and unknown', async () => {
    const stored: RawStored[] = ALL_FIVE_VALUES.map((v, idx) => ({
      clip_id: `blk_${v.key}`,
      title: v.title,
      account: 'acc1',
      platform: 'youtube',
      campaign: 'Made Up Sponsor',
      state: 'blocked',
      why: 'Daily cap reached.',
      why_code: 'daily_cap',
      held_at: atMinutesAgo(40 + idx),
      ad_label: v.val as any
    }))
    const { user } = await openClipsWith({ stored })
    for (const v of ALL_FIVE_VALUES) await adInDetails(user, v.title, v.val, `blocked/${String(v.val)}`)
  })
})

describe('Point 3: Several accounts at once (Send to bot with 3 accounts, 2nd and 3rd chosen, menu + details + next clip)', () => {
  const threeAccounts = [
    { id: 'acc1', platform: 'youtube', handle: 'First Channel', state: 'connected', posting: true },
    { id: 'acc2', platform: 'instagram', handle: 'second_gram', state: 'connected', posting: true },
    { id: 'acc3', platform: 'tiktok', handle: 'third_tok', state: 'connected', posting: true }
  ]

  function makeThreeLocalJobs() {
    const specs = [
      { id: 'job_a', title: 'Local Alpha', path: '/tmp/made-up/clips/alpha.mp4' },
      { id: 'job_b', title: 'Local Beta', path: '/tmp/made-up/clips/beta.mp4' },
      { id: 'job_c', title: 'Local Gamma', path: '/tmp/made-up/clips/gamma.mp4' }
    ]
    const jobs: JobSummary[] = specs.map((s, i) => ({
      id: s.id,
      title: s.title,
      ingested: true,
      rendered: true,
      source: `/tmp/made-up/${s.id}.mp4`,
      status: 'done',
      started_at: atMinutesAgo(50 - i * 5)
    }))
    const jobResults: Record<string, JobResults> = {}
    for (const s of specs) {
      jobResults[s.id] = {
        job_id: s.id,
        dir: `/tmp/made-up/${s.id}`,
        ingest: {
          title: s.title,
          media_path: `/tmp/made-up/${s.id}.mp4`,
          heatmap: null,
          probe: { duration_sec: 120, width: 1920, height: 1080 }
        },
        score: {
          clips: [
            {
              start: 5,
              end: 30,
              score: 8.4,
              best_platform: 'youtube',
              platform_scores: { youtube: 8.4, instagram: 8.2, tiktok: 8.3 },
              subscores: {},
              adjustments: [],
              signals_fired: ['hook'],
              signals_missing: [],
              confidence: 'high',
              summary: s.title,
              arousal_pct: 75,
              heatmap_pct: null,
              curve_score: 8.0,
              music: null
            }
          ],
          llm_mode: 'publik',
          model: 'made-up-model',
          scored_count: 1
        },
        render: {
          outputs: [
            {
              clip: 0,
              path: s.path,
              score: 8.4,
              best_platform: 'youtube',
              duration: 25,
              words: 50,
              event_tags: 1
            }
          ],
          emoji_ok: true,
          caption_preset: 'classic'
        },
        events: null,
        candidates: null
      }
    }
    const igOverview = {
      connected: false,
      username: null,
      last_synced_at: null,
      linked: [],
      unlinked: [],
      clip_library: specs.map(s => ({
        job_id: s.id,
        clip_index: 0,
        summary: s.title,
        duration: 25,
        reels_score: 8.4,
        thumb: null,
        linked: false
      })),
      report: { pairs: 0, ready: false },
      calibration: {
        active: { version: 1, constants: {} },
        history: [],
        qualifying_outcomes: 0,
        recomputable_outcomes: 0,
        threshold: 10
      }
    }
    return { jobs, jobResults, igOverview }
  }

  it('from the card menu: choosing the 2nd account (acc2) on Clip A, 3rd account (acc3) on Clip B, then 2nd account on Clip C sends the exact chosen account each time', async () => {
    const { jobs, jobResults, igOverview } = makeThreeLocalJobs()
    const { fake, user } = await openClipsWith({ accounts: threeAccounts, jobs, jobResults, igOverview })

    const sequence = [
      { title: 'Local Alpha', account: 'acc2', file: '/tmp/made-up/clips/alpha.mp4' },
      { title: 'Local Beta', account: 'acc3', file: '/tmp/made-up/clips/beta.mp4' },
      { title: 'Local Gamma', account: 'acc2', file: '/tmp/made-up/clips/gamma.mp4' }
    ]
    for (const [i, step] of sequence.entries()) {
      const menu = await openMenu(user, card(step.title))
      await user.click(menu.getByRole('menuitem', { name: 'View details' }))
      await settle(40)
      const d = dialog()!
      const sel = within(d).getByRole('combobox', { name: 'Account to queue for' }) as HTMLSelectElement
      expect(sel.options).toHaveLength(3)
      await user.selectOptions(sel, step.account)
      expect(fake.of('clip-queue'), 'choosing an account alone sends nothing').toHaveLength(i)
      await user.click(within(d).getByRole('button', { name: /^Send to bot$/i }))
      await settle(60)

      expect(fake.of('clip-queue')).toHaveLength(i + 1)
      expect(fake.flags(fake.of('clip-queue')[i].args)).toMatchObject({ file: step.file, account: step.account })
      await closeDetails(user)
    }
  })

  it('from clip detail sheets: choosing 2nd account (acc2) on Clip A, 3rd account (acc3) on Clip B, then 2nd account on Clip C sends the exact chosen account each time', async () => {
    const { jobs, jobResults, igOverview } = makeThreeLocalJobs()
    const { fake, user } = await openClipsWith({ accounts: threeAccounts, jobs, jobResults, igOverview })

    const sequence = [
      { title: 'Local Alpha', account: 'acc2', file: '/tmp/made-up/clips/alpha.mp4' },
      { title: 'Local Beta', account: 'acc3', file: '/tmp/made-up/clips/beta.mp4' },
      { title: 'Local Gamma', account: 'acc2', file: '/tmp/made-up/clips/gamma.mp4' }
    ]

    for (let i = 0; i < sequence.length; i++) {
      const step = sequence[i]
      const d = await openDetails(user, step.title)

      const sel = within(d).getByRole('combobox') as HTMLSelectElement
      expect(sel.options).toHaveLength(3)
      await user.selectOptions(sel, step.account)
      await user.click(within(d).getByRole('button', { name: /send to bot|queue/i }))
      await settle(60)

      expect(fake.of('clip-queue')).toHaveLength(i + 1)
      expect(fake.flags(fake.of('clip-queue')[i].args)).toMatchObject({
        file: step.file,
        account: step.account
      })

      if (dialog()) {
        await user.keyboard('{Escape}')
        await settle(30)
      }
    }
  })

  it('in Post now inside clip detail sheet: choosing the 2nd (acc2) or 3rd (acc3) account selects and sends that account', async () => {
    const stored: RawStored[] = [
      { clip_id: 'pn_1', title: 'Stored Post One', account: 'acc1', platform: 'youtube', state: 'ready' },
      { clip_id: 'pn_2', title: 'Stored Post Two', account: null, platform: 'youtube', state: 'ready' }
    ]
    const { fake, user } = await openClipsWith({ accounts: threeAccounts, stored })

    // 1. Clip with existing account acc1 -> choose 2nd account (acc2)
    let d = await openDetails(user, 'Stored Post One')
    let accSel = within(d).getByLabelText(/account for post now/i) as HTMLSelectElement
    expect([...accSel.options].map(o => o.value)).toEqual(['acc1', 'acc2', 'acc3'])
    await user.selectOptions(accSel, 'acc2')
    const val1 = accSel.value
    await user.click(within(d).getByRole('button', { name: /post now/i }))
    await settle(60)
    const expectedSha = fakeRenderSha256('/tmp/made-up/clips/clip_01.mp4', 'hash-v1')
    const ctxCalls1 = fake.other.filter((c: any) => c.cmd === 'edit_tool' && c.args?.args?.[0] === 'context')
    expect(ctxCalls1.some((c: any) => JSON.stringify(c.args?.args) === JSON.stringify(['context', 'job_1', '0', '--render-sha256']))).toBe(true)
    const flags1 = fake.flags(fake.of('post-now').at(-1)!.args)
    const sent1 = flags1.account
    expect(flags1).toEqual({ clip: 'pn_1', account: 'acc2', 'render-sha256': expectedSha })
    expect(text(d)).toContain('Posted')
    expect((within(d).getByRole('button', { name: /post now/i }) as HTMLButtonElement).disabled).toBe(true)
    await user.keyboard('{Escape}')
    await settle(30)

    // 2. Clip with null account -> choose 3rd account (acc3)
    d = await openDetails(user, 'Stored Post Two')
    accSel = within(d).getByLabelText(/account for post now/i) as HTMLSelectElement
    await user.selectOptions(accSel, 'acc3')
    const val2 = accSel.value
    await user.click(within(d).getByRole('button', { name: /post now/i }))
    await settle(60)
    const flags2 = fake.flags(fake.of('post-now').at(-1)!.args)
    const sent2 = flags2.account
    expect(flags2).toEqual({ clip: 'pn_2', account: 'acc3', 'render-sha256': expectedSha })
    expect(text(d)).toContain('Posted')
    expect((within(d).getByRole('button', { name: /post now/i }) as HTMLButtonElement).disabled).toBe(true)

    expect({ val1, sent1, val2, sent2 }).toEqual({
      val1: 'acc2',
      sent1: 'acc2',
      val2: 'acc3',
      sent2: 'acc3'
    })
  })
})
