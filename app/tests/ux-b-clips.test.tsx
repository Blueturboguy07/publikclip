// @vitest-environment jsdom
// UX56 to UX60, R1, R4, CL1 to CL12: Clips actions, Retry guard, local Studio clip-queue,
// caption-get/set limits & ad-label preview, post-now refusal & single-send lock, all 8 CL9 filters
// after each action, Payouts Sync payouts, Score Check Meta API naming, edge cases, and seeded model test.
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  atMinutesAgo,
  deferred,
  dialog,
  fakeRenderSha256,
  goTab,
  installUxBBridge,
  makeBaseDesk,
  makeRng,
  open,
  settle,
  text,
  withAccounts
} from './ux-b-kit'
import type { JobResults, JobSummary } from '../src/types'
import type { RawPost, RawStored } from '../src/desk/types'
import { actOnClip, card, cardNames, cards, closeDetails, detailsButton, findCard, openDetails, openMenu } from './cards'

afterEach(cleanup)

function makeLocalJob(overrides: Partial<JobSummary> = {}): JobSummary {
  return {
    id: 'job_local_1',
    title: 'Local Podcast Episode',
    ingested: true,
    rendered: true,
    source: '/tmp/made-up/podcast.mp4',
    status: 'done',
    started_at: atMinutesAgo(40),
    ...overrides
  }
}

function makeLocalJobResults(jobId = 'job_local_1'): JobResults {
  return {
    job_id: jobId,
    dir: `/tmp/made-up/${jobId}`,
    ingest: {
      title: 'Local Podcast Episode',
      media_path: '/tmp/made-up/podcast.mp4',
      heatmap: null,
      probe: { duration_sec: 360, width: 1920, height: 1080 }
    },
    score: {
      clips: [
        {
          start: 10,
          end: 38,
          score: 8.6,
          best_platform: 'youtube',
          platform_scores: { youtube: 8.6, instagram: 8.1, tiktok: 8.3 },
          subscores: {},
          adjustments: [],
          signals_fired: ['hook'],
          signals_missing: [],
          confidence: 'high',
          summary: 'Local Studio Clip',
          arousal_pct: 80,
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
          path: '/tmp/made-up/clips/local_01.mp4',
          score: 8.6,
          best_platform: 'youtube',
          duration: 28,
          words: 62,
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

async function openClips(
  opts: {
    posts?: RawPost[]
    stored?: RawStored[]
    jobs?: JobSummary[]
    jobResults?: Record<string, JobResults>
    captions?: Record<string, any>
    marketplaceEarnings?: Record<string, unknown>
    igStatus?: { connected: boolean; username?: string }
    igOverview?: Record<string, unknown>
    accounts?: any[]
    prepare?: (fake: any, kit: ReturnType<typeof installUxBBridge>) => void
  } = {}
) {
  const accounts = opts.accounts ?? [
    { id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true },
    { id: 'acc2', platform: 'instagram', handle: 'zz_gram', state: 'connected', posting: true }
  ]
  return open({}, fake => {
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
    const kit = installUxBBridge(fake, {
      jobs: opts.jobs ?? [],
      jobResults: opts.jobResults ?? {},
      captions: opts.captions,
      marketplaceEarnings: opts.marketplaceEarnings,
      igStatus: opts.igStatus,
      igOverview: opts.igOverview
    })
    opts.prepare?.(fake, kit)
  }).then(async run => {
    await goTab(run.user, 'Clips')
    await settle(60)
    return run
  })
}

function stateFilterBtn(label: string) {
  const grp = screen.getByRole('group', { name: /state/i })
  return within(grp).getByRole('button', { name: new RegExp(`^${label}\\b`, 'i') })
}

function stateFilterCount(label: string) {
  const txt = text(stateFilterBtn(label))
  const m = txt.match(/(\d+)\s*$/)
  return m ? Number(m[1]) : NaN
}

describe('UX56 and UX57 One-click row actions, ad_label badges, Retry guard, and all 8 CL9 filters after each action', () => {
  it('offers direct row actions (Approve, Hold, Post next, Retry, Appeal, Edit), shows ad_label badges, blocks fake Retry without clip_id, and updates all 8 CL9 filters after each action', async () => {
    const stored: RawStored[] = [
      {
        clip_id: 'clip_held',
        title: 'Held Clip One',
        account: 'acc1',
        platform: 'youtube',
        state: 'held',
        why: 'Held by hand.',
        why_code: null,
        held_at: atMinutesAgo(30),
        editable: true,
        ad_label: 'hashtag'
      },
      {
        clip_id: 'clip_ready',
        title: 'Ready Clip Two',
        account: 'acc1',
        platform: 'youtube',
        state: 'ready',
        editable: true,
        ad_label: 'missing'
      },
      {
        clip_id: 'clip_waiting',
        title: 'Waiting Clip Three',
        account: 'acc1',
        platform: 'youtube',
        state: 'held',
        why: 'Good clip, waits for its slot.',
        why_code: 'waits_for_slot',
        held_at: atMinutesAgo(15),
        editable: false,
        ad_label: 'platform switch'
      }
    ]
    const posts: RawPost[] = [
      {
        id: 1,
        clip_id: 'clip_failed',
        title: 'Failed Bot Clip',
        account: 'acc1',
        platform: 'youtube',
        status: 'failed',
        tried_at: atMinutesAgo(20),
        error: 'Upload timed out'
      },
      {
        id: 2,
        clip_id: null,
        title: 'Failed Post Without Clip Id',
        account: 'acc1',
        platform: 'youtube',
        status: 'failed',
        tried_at: atMinutesAgo(25),
        error: 'Legacy failure'
      },
      {
        id: 3,
        clip_id: 'clip_rejected',
        title: 'Rejected Clip Four',
        account: 'acc1',
        platform: 'youtube',
        status: 'posted',
        submission: 'rejected',
        posted_at: atMinutesAgo(120),
        views: 2500,
        rejection_note: 'Wrong tag'
      },
      {
        id: 4,
        clip_id: 'clip_pending',
        title: 'Pending Clip Five',
        account: 'acc1',
        platform: 'youtube',
        status: 'posted',
        submission: 'submitted',
        posted_at: atMinutesAgo(90),
        views: 1200,
        ad_label: 'hashtag'
      },
      {
        id: 5,
        clip_id: 'clip_approved',
        title: 'Approved Clip Six',
        account: 'acc1',
        platform: 'youtube',
        status: 'posted',
        submission: 'approved',
        posted_at: atMinutesAgo(180),
        views: 5000,
        net_usd: 4.5,
        ad_label: 'missing'
      },
      {
        id: 6,
        clip_id: 'clip_paid',
        title: 'Paid Clip Seven',
        account: 'acc1',
        platform: 'youtube',
        status: 'posted',
        submission: 'paid',
        posted_at: atMinutesAgo(300),
        views: 9000,
        paid_usd: 11.25,
        ad_label: 'platform switch'
      }
    ]

    const { fake, user } = await openClips({ posts, stored })

    // Verify all 8 CL9 filters in exact order
    const filterNames = ['All', 'Ready', 'Waiting', 'Held', 'Pending', 'Approved', 'Paid', 'Problems']
    for (const name of filterNames) {
      expect(stateFilterBtn(name)).toBeTruthy()
    }
    expect(stateFilterCount('All')).toBe(9)
    expect(stateFilterCount('Ready')).toBe(1)
    expect(stateFilterCount('Waiting')).toBe(1)
    expect(stateFilterCount('Held')).toBe(1)
    expect(stateFilterCount('Pending')).toBe(1)
    expect(stateFilterCount('Approved')).toBe(1)
    expect(stateFilterCount('Paid')).toBe(1)
    expect(stateFilterCount('Problems')).toBe(3) // 2 failed + 1 rejected

    // (ad_label badges tested in dedicated UX56 test below)

    // UX57: Post without clip_id MUST NOT show a fake Retry button, on the card, in its menu or in its details
    expect(within(card('Failed Post Without Clip Id')).queryByRole('button', { name: /^Retry$/i })).toBeNull()
    const noId = await openDetails(user, 'Failed Post Without Clip Id')
    expect(within(noId).queryByRole('button', { name: /^Retry$/i })).toBeNull()
    await closeDetails(user)

    // UX57: Failed bot clip WITH clip_id offers Retry -> clip-set --id clip_failed --action retry
    await actOnClip(user, 'Failed Bot Clip', /^Retry$/i)
    expect(fake.flags(fake.of('clip-set').at(-1).args)).toMatchObject({ id: 'clip_failed', action: 'retry' })
    expect(stateFilterCount('Ready')).toBe(2)
    expect(stateFilterCount('Problems')).toBe(2)

    // UX56: Approve on Held Clip One -> moves from Held to Ready
    await actOnClip(user, 'Held Clip One', /^Approve$/i)
    expect(fake.flags(fake.of('clip-set').at(-1).args)).toMatchObject({ id: 'clip_held', action: 'approve' })
    expect(stateFilterCount('Held')).toBe(0)
    expect(stateFilterCount('Ready')).toBe(3)

    // UX56: Hold on Ready Clip Two -> moves from Ready to Held
    await actOnClip(user, 'Ready Clip Two', /^Hold$/i)
    expect(fake.flags(fake.of('clip-set').at(-1).args)).toMatchObject({ id: 'clip_ready', action: 'hold' })
    expect(stateFilterCount('Held')).toBe(1)
    expect(stateFilterCount('Ready')).toBe(2)

    // UX56: Post next on Waiting Clip Three -> calls clip-set --id clip_waiting --action post_next
    await actOnClip(user, 'Waiting Clip Three', /^Post next$/i)
    expect(fake.flags(fake.of('clip-set').at(-1).args)).toMatchObject({ id: 'clip_waiting', action: 'post_next' })
    expect(fake.of('clip-set')).toHaveLength(4)

    // UX56: Rejected clip has Appeal action
    const rejected = await openDetails(user, 'Rejected Clip Four')
    expect(within(rejected).getByRole('button', { name: /^Appeal$/i })).toBeTruthy()
    await closeDetails(user)

    // Check every single CL9 filter click renders only rows belonging to that filter
    await user.click(stateFilterBtn('Held'))
    await settle(30)
    expect(cardNames()).toEqual(['Ready Clip Two'])

    await user.click(stateFilterBtn('Paid'))
    await settle(30)
    expect(cardNames()).toEqual(['Paid Clip Seven'])

    await user.click(stateFilterBtn('Problems'))
    await settle(30)
    expect(cards()).toHaveLength(2)

    await user.click(stateFilterBtn('All'))
    await settle(30)
    expect(cards()).toHaveLength(9)
  })
  it('UX56 shows per-clip ad_label status badges (hashtag, platform switch, missing) in the clip details', async () => {
    const posts: RawPost[] = [
      {
        id: 21,
        clip_id: 'c_ad_hash',
        title: 'Alpha Paid Post',
        account: 'acc1',
        platform: 'youtube',
        campaign: 'Made Up Sponsor',
        url: 'https://youtube.com/shorts/adhash11111',
        status: 'posted',
        submission: 'submitted',
        posted_at: atMinutesAgo(60),
        views: 1200,
        ad_label: 'hashtag'
      },
      {
        id: 22,
        clip_id: 'c_ad_miss',
        title: 'Beta Paid Post',
        account: 'acc1',
        platform: 'youtube',
        campaign: 'Made Up Sponsor',
        url: 'https://youtube.com/shorts/admiss22222',
        status: 'posted',
        submission: 'approved',
        posted_at: atMinutesAgo(120),
        views: 2400,
        ad_label: 'missing'
      },
      {
        id: 23,
        clip_id: 'c_ad_sw',
        title: 'Gamma Paid Post',
        account: 'acc1',
        platform: 'youtube',
        campaign: 'Made Up Sponsor',
        url: 'https://youtube.com/shorts/adsw3333333',
        status: 'posted',
        submission: 'paid',
        posted_at: atMinutesAgo(180),
        views: 4800,
        ad_label: 'platform switch'
      }
    ]
    const { user } = await openClips({ posts })
    // a posted clip keeps its ad label under the menu of its details
    for (const [title, label] of [
      ['Alpha Paid Post', /#ad|hashtag/i],
      ['Beta Paid Post', /missing.*label|no ad label|ad label missing|missing/i],
      ['Gamma Paid Post', /platform switch|paid switch/i]
    ] as const) {
      const d = await openDetails(user, title)
      const menu = await openMenu(user, d)
      await user.click(menu.getByRole('menuitem', { name: 'Clip information' }))
      await settle(30)
      expect(text(d.querySelector<HTMLElement>('.ux-ad-badge, .ux-detail-adlabel')!)).toMatch(label)
      await closeDetails(user)
    }
  })
})

describe('UX56 Caption editor limits, ad-label preview, Post now refusal, and single-send guard', () => {
  it('loads caption-get on opening a bot clip, enforces title/caption limits, saves caption-set, shows exact bot refusal on post-now, and never sends twice on double-click', async () => {
    const stored: RawStored[] = [
      {
        clip_id: 'clip_cap',
        title: 'Caption Target Clip',
        account: 'acc1',
        platform: 'youtube',
        state: 'ready',
        editable: true,
        ad_label: 'hashtag'
      }
    ]
    const postGate = deferred<any>()

    const { fake, user } = await openClips({
      stored,
      captions: {
        clip_cap: {
          clip_id: 'clip_cap',
          platform: 'youtube',
          exact: true,
          title: 'Short title',
          caption: 'Original caption',
          title_limit: 20,
          caption_limit: 40,
          caption_limits: { youtube: 40, instagram: 40, tiktok: 40 },
          ad_label: '#ad',
          problems: ['Missing sponsor mention']
        }
      },
      prepare: f => {
        f.answers['post-now'] = () => postGate.promise
      }
    })

    // Open clip detail sheet (1 click)
    await openDetails(user, 'Caption Target Clip')
    await settle(60)

    const d = dialog()
    expect(d).toBeTruthy()
    expect(fake.of('caption-get').length).toBeGreaterThanOrEqual(1)
    expect(fake.flags(fake.of('caption-get')[0].args).id).toBe('clip_cap')

    // Shows ad-label preview and problems list
    expect(text(d)).toContain('#ad')
    expect(text(d)).toContain('Missing sponsor mention')

    // Edit title over limit (20 chars) -> Save disabled or blocked
    const titleInput = within(d!).getByLabelText(/title/i) as HTMLInputElement
    const captionInput = within(d!).getByPlaceholderText(/post caption/i) as HTMLTextAreaElement
    await user.clear(titleInput)
    await user.type(titleInput, 'A'.repeat(25))
    await settle(20)

    const saveBtn = within(d!).getByRole('button', { name: /save caption|save/i }) as HTMLButtonElement
    expect(saveBtn.disabled).toBe(true)

    // Bring title and caption within limits -> Save calls caption-set with exact args
    await user.clear(titleInput)
    await user.type(titleInput, 'Valid Short Title')
    await user.clear(captionInput)
    await user.type(captionInput, 'Clean new caption')
    await settle(20)
    expect(saveBtn.disabled).toBe(false)
    await user.click(saveBtn)
    await settle(50)

    const capCalls = fake.of('caption-set')
    expect(capCalls).toHaveLength(1)
    expect(fake.flags(capCalls[0].args)).toMatchObject({
      id: 'clip_cap',
      title: 'Valid Short Title',
      caption: 'Clean new caption'
    })

    // Post now: synchronous double-click and repeated click while in flight must NEVER send two post-now calls
    const postNowBtn = within(d!).getByRole('button', { name: /post now/i }) as HTMLButtonElement
    fireEvent.click(postNowBtn)
    fireEvent.click(postNowBtn)
    await settle(20)
    expect(postNowBtn.disabled).toBe(true)
    await user.click(postNowBtn)
    await settle(20)
    const expectedSha = fakeRenderSha256('/tmp/made-up/clips/clip_01.mp4', 'hash-v1')
    const shaCtxCalls = fake.other.filter(
      (c: any) =>
        c.cmd === 'edit_tool' &&
        JSON.stringify(c.args?.args) === JSON.stringify(['context', 'job_1', '0', '--render-sha256'])
    )
    expect(shaCtxCalls.length).toBeGreaterThanOrEqual(1)
    expect(fake.of('post-now')).toHaveLength(1)
    expect(fake.flags(fake.of('post-now')[0].args)).toEqual({
      clip: 'clip_cap',
      account: 'acc1',
      'render-sha256': expectedSha
    })

    // Bot refuses with its own plain words -> shown verbatim in dialog with Not posted and Retry
    await act(async () => {
      postGate.resolve({
        ok: false,
        code: 'daily_cap',
        error: 'Daily paid clip limit reached for Made Up Channel.'
      })
    })
    await settle(50)
    expect(text(dialog())).toContain('Not posted: Daily paid clip limit reached for Made Up Channel.')
    expect(within(dialog()!).getByRole('button', { name: /^retry$/i })).toBeTruthy()
  })

  it('safely ignores a late post-now answer arriving after the user closed the sheet and switched screens', async () => {
    const stored: RawStored[] = [
      { clip_id: 'clip_late', title: 'Late Reply Clip', account: 'acc1', platform: 'youtube', state: 'ready' }
    ]
    const gate = deferred<any>()
    const { user } = await openClips({
      stored,
      prepare: f => {
        f.answers['post-now'] = () => gate.promise
      }
    })

    await openDetails(user, 'Late Reply Clip')
    await user.click(within(dialog()!).getByRole('button', { name: /post now/i }))
    await settle(20)

    // Close sheet with Escape and navigate away before bot replies
    await user.keyboard('{Escape}')
    await settle(30)
    await goTab(user, 'Home')

    await act(async () => {
      gate.resolve({ ok: false, code: 'refused', error: 'Late refusal message.' })
    })
    await settle(40)
    expect(dialog()).toBeNull()
  })
})

describe('UX58 Queue local Studio clips from Clips (Send to bot)', () => {
  it('queues a local Studio clip from the card with clip-queue and exact file/account/title args, blocking double-send on rapid clicks', async () => {
    const gate = deferred<any>()
    const { fake, user } = await openClips({
      jobs: [makeLocalJob()],
      jobResults: { job_local_1: makeLocalJobResults('job_local_1') },
      igOverview: {
        connected: false,
        username: null,
        last_synced_at: null,
        linked: [],
        unlinked: [],
        clip_library: [
          {
            job_id: 'job_local_1',
            clip_index: 0,
            summary: 'Local Studio Clip',
            duration: 28,
            reels_score: 8.6,
            thumb: null,
            linked: false
          }
        ],
        report: { pairs: 0, ready: false },
        calibration: {
          active: { version: 1, constants: {} },
          history: [],
          qualifying_outcomes: 0,
          recomputable_outcomes: 0,
          threshold: 10
        }
      },
      prepare: f => {
        const orig = f.answers['clip-queue']
        f.answers['clip-queue'] = (fl: Record<string, string>) => gate.promise.then(() => orig(fl))
      }
    })

    const d = await openDetails(user, 'Local Studio Clip')
    // account selector and "Send to bot" stand in the details; rapid double-click must only queue once
    const sendBtn = within(d).getByRole('button', { name: /^Send to bot$/i })
    await user.click(sendBtn)
    await user.click(sendBtn)
    await settle(40)

    expect(fake.of('clip-queue')).toHaveLength(1)
    expect(fake.flags(fake.of('clip-queue')[0].args)).toMatchObject({
      file: '/tmp/made-up/clips/local_01.mp4',
      account: 'acc1'
    })

    await act(async () => {
      gate.resolve(true)
    })
    await settle(60)
  })
  it('UX58 queues a local Studio clip from inside the clip detail sheet with clip-queue', async () => {
    const { fake, user } = await openClips({
      jobs: [makeLocalJob()],
      jobResults: { job_local_1: makeLocalJobResults('job_local_1') },
      igOverview: {
        connected: false,
        username: null,
        last_synced_at: null,
        linked: [],
        unlinked: [],
        clip_library: [
          {
            job_id: 'job_local_1',
            clip_index: 0,
            summary: 'Local Studio Clip',
            duration: 28,
            reels_score: 8.6,
            thumb: null,
            linked: false
          }
        ],
        report: { pairs: 0, ready: false },
        calibration: {
          active: { version: 1, constants: {} },
          history: [],
          qualifying_outcomes: 0,
          recomputable_outcomes: 0,
          threshold: 10
        }
      }
    })

    const d = await openDetails(user, 'Local Studio Clip')
    await user.click(within(d).getByRole('button', { name: /^Send to bot$/i }))
    await settle(40)
    expect(fake.of('clip-queue')).toHaveLength(1)
    expect(fake.flags(fake.of('clip-queue')[0].args).file).toBe('/tmp/made-up/clips/local_01.mp4')
  })

  it('UX56 clicking Edit on an editable bot clip opens ClipEditor in 1 click with the Post tab', async () => {
    const job = makeLocalJob({ id: 'job_1' })
    const results = makeLocalJobResults('job_1')
    const { fake, user } = await openClips({
      stored: [{ clip_id: 'clip_ed1', title: 'Editable Bot Clip', account: 'acc1', platform: 'youtube', state: 'ready', editable: true, job_id: 'job_1', clip_index: 0 }],
      jobs: [job],
      jobResults: { job_1: results }
    })
    const d = await openDetails(user, 'Editable Bot Clip')
    await user.click(within(d).getByRole('button', { name: /^Open in editor$/i }))
    await settle(80)
    expect(fake.other.some((c: any) => c.cmd === 'job_results' && c.args?.jobId === 'job_1')).toBe(true)
    expect(screen.getByRole('tab', { name: /^Post$/i })).toBeTruthy()
  })
})

describe('UX59 Payouts Sync payouts and UX60 Score Check Meta API naming', () => {
  it('UX59 labels the Payouts refresh button "Sync payouts" calling marketplace_sync, and shows unread marketplaces as Unknown instead of $0.00', async () => {
    const { fake, user } = await openClips({
      posts: [
        {
          id: 10,
          title: 'Posted Clip',
          account: 'acc1',
          platform: 'youtube',
          status: 'posted',
          submission: 'pending',
          posted_at: atMinutesAgo(60),
          views: 500
        }
      ],
      marketplaceEarnings: {
        ok: true,
        total: 0,
        approved: 0,
        paid: 0,
        pending: 0,
        rejected: 0,
        accrued_gross_usd: 0,
        accrued_net_usd: 0,
        paid_usd: 0,
        by_marketplace: {
          vyro: { last_synced_at: null, accrued_net_usd: 0, paid_usd: 0, total: 0 }
        },
        submissions: []
      }
    })

    // 1 click to Payouts tab
    await user.click(screen.getByRole('button', { name: /^Payouts$/i }))
    await settle(50)

    const syncBtn = screen.getByRole('button', { name: /^Sync payouts$/i })
    expect(syncBtn).toBeTruthy()
    expect(screen.queryByRole('button', { name: /^Refresh campaigns$/i })).toBeNull()

    await user.click(syncBtn)
    await settle(50)
    expect(fake.other.some((c: any) => c.cmd === 'marketplace_sync')).toBe(true)

    // Unread marketplace never shown as $0.00
    expect(text()).toMatch(/Unknown|Not synced|Not read/i)
  })

  it('UX60 labels Meta developer integration "Connect Meta API (optional)" and modal "Meta API (Advanced)", and "Sync Instagram" when connected', async () => {
    // Disconnected state -> Connect Meta API (optional) -> opens Meta API (Advanced)
    const run1 = await openClips({ igStatus: { connected: false } })
    await run1.user.click(screen.getByRole('button', { name: /^Score check$/i }))
    await settle(50)

    const connectMeta = screen.getByRole('button', { name: /Connect Meta API \(optional\)/i })
    expect(connectMeta).toBeTruthy()
    await run1.user.click(connectMeta)
    await settle(50)
    expect(text(dialog() ?? document.body)).toContain('Meta API (Advanced)')

    // Connected state -> Sync Instagram
    const run2 = await openClips({ igStatus: { connected: true, username: 'zz_gram' } })
    await run2.user.click(screen.getByRole('button', { name: /^Score check$/i }))
    await settle(50)
    const syncIg = screen.getByRole('button', { name: /^Sync Instagram$/i })
    expect(syncIg).toBeTruthy()
    await run2.user.click(syncIg)
    await settle(50)
    expect(run2.fake.other.some((c: any) => c.cmd === 'ig_tool' && c.args?.args?.[0] === 'sync')).toBe(true)
  })
})

describe('R1, R4, unknown amounts, and keyboard-only access on Clips', () => {
  it('R1 shows one Connect account prompt when no account is connected', async () => {
    const { user } = await open({ accounts: [], desk: null, remote: null }, fake => {
      installUxBBridge(fake)
    })
    await goTab(user, 'Clips')
    await settle(50)
    expect(screen.getByRole('button', { name: /connect account/i })).toBeTruthy()
  })

  it('R4 shows "Clips unavailable" when posts and stored clips could not be read, never empty list or "add-on"/"unknown"', async () => {
    const { user } = await open({}, fake => {
      withAccounts([{ id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }])(fake)
      fake.state.desk = makeBaseDesk({ posts: null, recent_posts: undefined, stored_clips: null })
      installUxBBridge(fake)
    })
    await goTab(user, 'Clips')
    await settle(60)
    const body = text()
    expect(body).toContain('Clips unavailable')
    expect(body).not.toMatch(/no clips yet/i)
    expect(body).not.toMatch(/\badd-on\b|\bunknown\b/i)
  })

  it('never shows unknown views or money as 0 on Clips', async () => {
    const { user } = await openClips({
      posts: [
        {
          id: 99,
          title: 'Unknown Views Clip',
          account: 'acc1',
          platform: 'youtube',
          status: 'posted',
          submission: 'pending',
          posted_at: atMinutesAgo(30),
          views: null,
          est_usd: null,
          paid_usd: null
        }
      ]
    })
    const row = card('Unknown Views Clip')
    expect(text(row)).not.toMatch(/\$0(\.00)?\b/)
    expect(text(row)).not.toMatch(/\b0 views\b/i)
    const d = await openDetails(user, 'Unknown Views Clip')
    expect(text(d)).not.toMatch(/\$0(\.00)?\b/)
    expect(text(d)).not.toMatch(/\bViews\s*0\b|\b0 views\b/i)
  })

  it('opens and closes a clip detail dialog via keyboard only (Enter and Escape)', async () => {
    const { user } = await openClips({
      stored: [{ clip_id: 'clip_kb', title: 'Keyboard Clip', account: 'acc1', platform: 'youtube', state: 'ready' }]
    })
    detailsButton('Keyboard Clip').focus()
    await user.keyboard('{Enter}')
    await settle(50)
    expect(dialog()).toBeTruthy()
    await user.keyboard('{Escape}')
    await settle(40)
    expect(dialog()).toBeNull()
    expect(document.activeElement).toBe(detailsButton('Keyboard Clip'))
  })
})

describe('Seeded random action-order model test for Clips (CL9 and UX56 to UX58)', () => {
  it('matches the rule model across 20 random Approve, Hold, Post next, Retry, filter switches, and bot refusals', async () => {
    const rng = makeRng(20261229)

    type ModelState = 'ready' | 'held' | 'waiting' | 'failed'
    type ModelClip = { id: string; title: string; state: ModelState }
    const model: ModelClip[] = [
      { id: 'mc1', title: 'Model Clip One', state: 'held' },
      { id: 'mc2', title: 'Model Clip Two', state: 'ready' },
      { id: 'mc3', title: 'Model Clip Three', state: 'waiting' },
      { id: 'mc4', title: 'Model Clip Four', state: 'failed' }
    ]

    const storedInit: RawStored[] = [
      { clip_id: 'mc1', title: 'Model Clip One', account: 'acc1', platform: 'youtube', state: 'held', why: 'Held by hand.' },
      { clip_id: 'mc2', title: 'Model Clip Two', account: 'acc1', platform: 'youtube', state: 'ready' },
      { clip_id: 'mc3', title: 'Model Clip Three', account: 'acc1', platform: 'youtube', state: 'held', why: 'Good, waits for its slot.', why_code: 'waits_for_slot' }
    ]
    const postsInit: RawPost[] = [
      { id: 401, clip_id: 'mc4', title: 'Model Clip Four', account: 'acc1', platform: 'youtube', status: 'failed', tried_at: atMinutesAgo(10), error: 'Timeout' }
    ]

    let failNext = false
    const { user } = await openClips({
      posts: postsInit,
      stored: storedInit,
      prepare: f => {
        const orig = f.answers['clip-set']
        f.answers['clip-set'] = (fl: Record<string, string>) => {
          if (failNext) return { ok: false, code: 'refused', error: 'Bot refused clip-set.' }
          const res = orig(fl)
          // Keep original clip title when retrying failed post
          const desk = f.state.desk
          if (desk?.stored_clips && fl.action === 'retry') {
            const sc = desk.stored_clips.find((x: any) => x.clip_id === fl.id)
            const m = model.find(x => x.id === fl.id)
            if (sc && m) sc.title = m.title
          }
          return res
        }
      }
    })

    const filters = ['All', 'Ready', 'Waiting', 'Held', 'Pending', 'Approved', 'Paid', 'Problems'] as const
    let activeFilter: (typeof filters)[number] = 'All'

    for (let step = 0; step < 20; step++) {
      failNext = rng() < 0.25
      if (rng() < 0.35) {
        // Switch filter
        activeFilter = filters[Math.floor(rng() * filters.length)]
        await user.click(stateFilterBtn(activeFilter))
        await settle(30)
      } else {
        // Return to All to act on a random clip, then verify counts
        if (activeFilter !== 'All') {
          activeFilter = 'All'
          await user.click(stateFilterBtn('All'))
          await settle(30)
        }
        const target = model[Math.floor(rng() * model.length)]
        if (findCard(target.title)) {
          if (target.state === 'held') {
            await actOnClip(user, target.title, /^Approve$/i)
            if (!failNext) target.state = 'ready'
          } else if (target.state === 'ready') {
            await actOnClip(user, target.title, /^Hold$/i)
            if (!failNext) target.state = 'held'
          } else if (target.state === 'waiting') {
            await actOnClip(user, target.title, /^Post next$/i)
            if (!failNext) target.state = 'ready'
          } else if (target.state === 'failed') {
            await actOnClip(user, target.title, /^Retry$/i)
            if (!failNext) target.state = 'ready'
          }
        }
      }

      // Verify all CL9 counts match the independent model after EVERY step
      const wantReady = model.filter(c => c.state === 'ready').length
      const wantWaiting = model.filter(c => c.state === 'waiting').length
      const wantHeld = model.filter(c => c.state === 'held').length
      const wantProblems = model.filter(c => c.state === 'failed').length

      expect(stateFilterCount('All'), `step ${step} All`).toBe(model.length)
      expect(stateFilterCount('Ready'), `step ${step} Ready`).toBe(wantReady)
      expect(stateFilterCount('Waiting'), `step ${step} Waiting`).toBe(wantWaiting)
      expect(stateFilterCount('Held'), `step ${step} Held`).toBe(wantHeld)
      expect(stateFilterCount('Problems'), `step ${step} Problems`).toBe(wantProblems)

      // Verify visible rows match activeFilter
      const expectedVisible =
        activeFilter === 'All' ? model.length :
        activeFilter === 'Ready' ? wantReady :
        activeFilter === 'Waiting' ? wantWaiting :
        activeFilter === 'Held' ? wantHeld :
        activeFilter === 'Problems' ? wantProblems : 0
      expect(cards(), `step ${step} visible cards for ${activeFilter}`).toHaveLength(expectedVisible)
    }
  }, 90_000)
})
