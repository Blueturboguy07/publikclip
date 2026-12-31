// @vitest-environment jsdom
// Point 4: Refusals across Campaigns, Clips, Appeals, and ClipEditor.
// After EVERY refused action (ok: false), every control on the screen shows what the bot
// still has, not what was clicked (profile, switch, skip, hold, account, text), including
// on the 2nd and 3rd items in each list.
import { cleanup, fireEvent, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  atMinutesAgo,
  dialog,
  fakeRenderSha256,
  goTab,
  installUxBBridge,
  makeAppealItem,
  makeBaseDesk,
  makeDefaultEditState,
  makeEditContext,
  open,
  settle,
  text,
  withAccounts
} from './ux-b-kit'
import type { JobResults, JobSummary, ProfitRankingItem } from '../src/types'
import type { RawCampaign, RawPost, RawStored } from '../src/desk/types'
import { card, closeDetails, openDetails } from './cards'

afterEach(cleanup)

const THREE_ACCOUNTS = [
  { id: 'acc1', platform: 'youtube', handle: 'First Channel', state: 'connected', posting: true },
  { id: 'acc2', platform: 'instagram', handle: 'second_gram', state: 'connected', posting: true },
  { id: 'acc3', platform: 'tiktok', handle: 'third_tok', state: 'connected', posting: true }
]

function listRows() {
  const ul = document.querySelector('ul.dk-rows')
  return ul ? [...ul.querySelectorAll<HTMLElement>(':scope > li')] : []
}

function findRow(title: string) {
  const row = listRows().find(r => (r.querySelector('strong')?.textContent ?? '').trim() === title)
  if (!row) throw new Error(`Row "${title}" not found`)
  return row
}

function profitToggle() {
  return (
    screen.queryByRole('switch', { name: /profit ranking/i }) ??
    screen.getByRole('checkbox', { name: /profit ranking/i })
  ) as HTMLInputElement
}

function isToggleOn(el: HTMLElement) {
  if (el.getAttribute('aria-checked') !== null) return el.getAttribute('aria-checked') === 'true'
  return (el as HTMLInputElement).checked
}

function stateFilterCount(label: string) {
  const grp = screen.getByRole('group', { name: /state/i })
  const txt = text(within(grp).getByRole('button', { name: new RegExp(`^${label}\\b`, 'i') }))
  const m = txt.match(/(\d+)\s*$/)
  return m ? Number(m[1]) : NaN
}

describe('Point 4: Campaigns refusals keep bot state for profile, switch, skip/work, and join (including 2nd and 3rd rows)', () => {
  it('keeps profile and Profit ranking switch on what the bot still has after profit-set refusals (both on and off)', async () => {
    const camps: RawCampaign[] = [
      { id: 'c1', key: 'clipster:c1', title: 'Camp One', source: 'clipster', status: 'joined', url: 'https://example.com/1', cpm: { youtube: 2 }, need: { youtube: 1000 }, min_views: 1000, ready: 1, posted: 1, paused: false, closed: false }
    ]
    const ranking: ProfitRankingItem[] = [
      { key: 'clipster:c1', id: 'c1', title: 'Camp One', source: 'clipster', joined: true, rank: 1, usd_per_clip: 3.0, state: 'keep', measured: 5, needed: 5, reason: 'Good pay.' }
    ]

    // Start with profile='steady', enabled=true; refuse every profit-set
    const run1 = await open({}, fake => {
      withAccounts(THREE_ACCOUNTS)(fake)
      fake.state.desk = makeBaseDesk({ campaigns: camps })
      installUxBBridge(fake, { profit: { enabled: true, profile: 'steady', ranking } })
      fake.answers['profit-set'] = () => ({ ok: false, code: 'refused', error: 'Bot refused profile change.' })
    })
    await goTab(run1.user, 'Campaigns')
    await settle(60)

    const steadyBtn = screen.getByRole('button', { name: /^Steady$/i })
    const boldBtn = screen.getByRole('button', { name: /^Big hits$/i })
    const winsBtn = screen.getByRole('button', { name: /^Quick wins$/i })
    const sw = profitToggle()

    expect(steadyBtn.getAttribute('aria-pressed')).toBe('true')
    expect(isToggleOn(sw)).toBe(true)

    // Click 3rd profile (Big hits) -> refused -> Steady stays pressed, Big hits stays false
    await run1.user.click(boldBtn)
    await settle(50)
    expect(text()).toContain('Bot refused profile change.')
    expect(steadyBtn.getAttribute('aria-pressed')).toBe('true')
    expect(boldBtn.getAttribute('aria-pressed')).toBe('false')
    expect(isToggleOn(sw)).toBe(true)

    // Click 4th profile (Quick wins) -> refused -> Steady stays pressed
    await run1.user.click(winsBtn)
    await settle(50)
    expect(steadyBtn.getAttribute('aria-pressed')).toBe('true')
    expect(winsBtn.getAttribute('aria-pressed')).toBe('false')

    // Click Profit ranking switch off -> refused -> switch stays ON
    await run1.user.click(sw)
    await settle(50)
    expect(isToggleOn(sw)).toBe(true)
    expect(steadyBtn.getAttribute('aria-pressed')).toBe('true')
    cleanup()

    // Start with enabled=false; click Profit ranking switch ON -> refused -> switch stays OFF
    const run2 = await open({}, fake => {
      withAccounts(THREE_ACCOUNTS)(fake)
      fake.state.desk = makeBaseDesk({ campaigns: camps })
      installUxBBridge(fake, { profit: { enabled: false, profile: 'wins', ranking } })
      fake.answers['profit-set'] = () => ({ ok: false, code: 'refused', error: 'Switch locked by bot.' })
    })
    await goTab(run2.user, 'Campaigns')
    await settle(60)
    const sw2 = profitToggle()
    expect(isToggleOn(sw2)).toBe(false)
    await run2.user.click(sw2)
    await settle(50)
    expect(text()).toContain('Switch locked by bot.')
    expect(isToggleOn(sw2)).toBe(false)
    expect(screen.getByRole('button', { name: /^Quick wins$/i }).getAttribute('aria-pressed')).toBe('true')
  })

  it('keeps 2nd and 3rd campaigns unchanged when Skip, Work on, or I joined this is refused by the bot', async () => {
    const camps: RawCampaign[] = [
      { id: 'c1', key: 'clipster:c1', title: 'Camp One', source: 'clipster', status: 'joined', url: 'https://example.com/1', cpm: { youtube: 3 }, need: { youtube: 1000 }, min_views: 1000, ready: 1, posted: 1, paused: false, closed: false },
      { id: 'c2', key: 'vyro:c2', title: 'Camp Two', source: 'vyro', status: 'joined', url: 'https://example.com/2', cpm: { youtube: 2 }, need: { youtube: 1000 }, min_views: 1000, ready: 1, posted: 1, paused: false, closed: false },
      { id: 'c3', key: 'clipster:c3', title: 'Camp Three', source: 'clipster', status: 'paused', url: 'https://example.com/3', cpm: { youtube: 1.5 }, need: { youtube: 1000 }, min_views: 1000, ready: 0, posted: 0, paused: true, paused_why: 'Skipped by hand', closed: false },
      { id: 'c4', key: 'clipster:c4', title: 'Camp Four Open', source: 'clipster', status: 'not_joined', url: 'https://example.com/4', cpm: { youtube: 1 }, need: { youtube: 1000 }, min_views: 1000, ready: 0, posted: 0, paused: false, closed: false }
    ]
    const ranking: ProfitRankingItem[] = [
      { key: 'clipster:c1', id: 'c1', title: 'Camp One', source: 'clipster', joined: true, rank: 1, usd_per_clip: 5.0, state: 'keep', measured: 5, needed: 5, reason: 'First.' },
      { key: 'vyro:c2', id: 'c2', title: 'Camp Two', source: 'vyro', joined: true, rank: 2, usd_per_clip: 3.0, state: 'keep', measured: 5, needed: 5, reason: 'Second.' },
      { key: 'clipster:c3', id: 'c3', title: 'Camp Three', source: 'clipster', joined: true, rank: 3, usd_per_clip: 2.0, state: 'wait', measured: 1, needed: 5, reason: 'Third.' },
      { key: 'clipster:c4', id: 'c4', title: 'Camp Four Open', source: 'clipster', joined: false, rank: 4, usd_per_clip: 1.0, state: 'test', measured: 0, needed: 5, reason: 'Fourth.' }
    ]

    const { user } = await open({}, fake => {
      withAccounts(THREE_ACCOUNTS)(fake)
      fake.state.desk = makeBaseDesk({ campaigns: camps })
      installUxBBridge(fake, { profit: { enabled: true, profile: 'max', ranking } })
      fake.answers['campaign-set'] = () => ({ ok: false, code: 'refused', error: 'Bot refused campaign action.' })
      fake.answers['campaign-joined'] = () => ({ ok: false, code: 'refused', error: 'Bot refused join confirmation.' })
    })
    await goTab(user, 'Campaigns')
    await settle(60)

    // 2nd campaign (Camp Two): click Skip -> refused -> still Joined with Skip button
    let row2 = findRow('Camp Two')
    await user.click(within(row2).getByRole('button', { name: /^Skip$/i }))
    await settle(60)
    expect(text()).toContain('Bot refused campaign action.')
    row2 = findRow('Camp Two')
    expect(within(row2).getByRole('button', { name: /^Skip$/i })).toBeTruthy()
    expect(within(row2).queryByRole('button', { name: /^Work on$/i })).toBeNull()

    // 3rd campaign (Camp Three): click Work on -> refused -> still Skipped with Work on button
    let row3 = findRow('Camp Three')
    await user.click(within(row3).getByRole('button', { name: /^Work on$/i }))
    await settle(60)
    row3 = findRow('Camp Three')
    expect(within(row3).getByRole('button', { name: /^Work on$/i })).toBeTruthy()
    expect(within(row3).queryByRole('button', { name: /^Skip$/i })).toBeNull()

    // 4th campaign (Camp Four Open): click I joined this -> refused -> stays Not joined with I joined this button
    let row4 = findRow('Camp Four Open')
    await user.click(within(row4).getByRole('button', { name: /^I joined this$/i }))
    await settle(60)
    expect(text()).toContain('Bot refused join confirmation.')
    row4 = findRow('Camp Four Open')
    expect(within(row4).getByRole('button', { name: /^I joined this$/i })).toBeTruthy()
  })
})

describe('Point 4: Clips refusals keep bot state for hold, approve, retry, account, text, and post-now (2nd and 3rd clips)', () => {
  it('keeps 2nd and 3rd clips in their real bot states and filter counts after refused Hold, Approve, Retry, Send to bot, caption-set, and post-now', async () => {
    const stored: RawStored[] = [
      { clip_id: 'cl_1', title: 'Clip Alpha', account: 'acc1', platform: 'youtube', state: 'ready' },
      { clip_id: 'cl_2', title: 'Clip Beta', account: 'acc1', platform: 'youtube', state: 'ready' },
      { clip_id: 'cl_3', title: 'Clip Gamma', account: 'acc1', platform: 'youtube', state: 'held', why: 'Held by hand.' }
    ]
    const posts: RawPost[] = [
      { id: 1, clip_id: 'cl_4', title: 'Clip Delta', account: 'acc1', platform: 'youtube', status: 'failed', tried_at: atMinutesAgo(10), error: 'Upload dropped' }
    ]
    const localJob: JobSummary = {
      id: 'job_loc2',
      title: 'Local Refusal Clip',
      ingested: true,
      rendered: true,
      source: '/tmp/made-up/loc2.mp4',
      status: 'done',
      started_at: atMinutesAgo(20)
    }
    const localRes: JobResults = {
      job_id: 'job_loc2',
      dir: '/tmp/made-up/job_loc2',
      ingest: { title: 'Local Refusal Clip', media_path: '/tmp/made-up/loc2.mp4', heatmap: null, probe: { duration_sec: 120, width: 1920, height: 1080 } },
      score: {
        clips: [{ start: 0, end: 25, score: 8.2, best_platform: 'youtube', platform_scores: { youtube: 8.2 }, subscores: {}, adjustments: [], signals_fired: [], signals_missing: [], confidence: 'high', summary: 'Local Refusal Clip', arousal_pct: 70, heatmap_pct: null, curve_score: 7.5, music: null }],
        llm_mode: 'publik',
        model: 'made-up',
        scored_count: 1
      },
      render: { outputs: [{ clip: 0, path: '/tmp/made-up/clips/loc2.mp4', score: 8.2, best_platform: 'youtube', duration: 25, words: 45, event_tags: 0 }], emoji_ok: true, caption_preset: 'classic' },
      events: null,
      candidates: null
    }

    const { fake, user } = await open({}, fake => {
      withAccounts(THREE_ACCOUNTS)(fake)
      fake.state.desk = makeBaseDesk({ posts, recent_posts: posts, stored_clips: stored, accounts: THREE_ACCOUNTS.map(a => ({ account: a.id, platform: a.platform, handle: a.handle, posts: 0, views: 0, views_read: 0 })) })
      installUxBBridge(fake, {
        jobs: [localJob],
        jobResults: { job_loc2: localRes },
        captions: {
          cl_2: { clip_id: 'cl_2', platform: 'youtube', title: 'Bot Title Two', caption: 'Bot Caption Two', title_limit: 80, caption_limit: 200, caption_limits: { youtube: 200 }, ad_label: '#ad', problems: [] }
        },
        igOverview: {
          connected: false,
          username: null,
          last_synced_at: null,
          linked: [],
          unlinked: [],
          clip_library: [{ job_id: 'job_loc2', clip_index: 0, summary: 'Local Refusal Clip', duration: 25, reels_score: 8.2, thumb: null, linked: false }],
          report: { pairs: 0, ready: false },
          calibration: { active: { version: 1, constants: {} }, history: [], qualifying_outcomes: 0, recomputable_outcomes: 0, threshold: 10 }
        }
      })
      fake.answers['clip-set'] = () => ({ ok: false, code: 'refused', error: 'Bot refused clip state change.' })
      fake.answers['clip-queue'] = () => ({ ok: false, code: 'refused', error: 'Account queue is full.' })
      fake.answers['caption-set'] = () => ({ ok: false, code: 'refused', error: 'Bot refused caption edit.' })
      fake.answers['post-now'] = () => ({ ok: false, code: 'refused', error: 'Quiet hours active for account.' })
    })
    await goTab(user, 'Clips')
    await settle(60)

    expect(stateFilterCount('Ready')).toBe(2)
    expect(stateFilterCount('Held')).toBe(1)
    expect(stateFilterCount('Problems')).toBe(1)

    // 1. Refuse Hold on 2nd clip (Clip Beta) -> stays Ready with Hold button
    let beta = await openDetails(user, 'Clip Beta')
    await user.click(within(beta).getByRole('button', { name: /^Hold$/i }))
    await settle(60)
    expect(text()).toContain('Bot refused clip state change.')
    expect(stateFilterCount('Ready')).toBe(2)
    expect(stateFilterCount('Held')).toBe(1)
    // the open details, and the details opened afresh, both show what the bot still has
    for (const fresh of [false, true]) {
      if (fresh) {
        await closeDetails(user)
        beta = await openDetails(user, 'Clip Beta')
      }
      expect(within(beta).getByRole('button', { name: /^Hold$/i })).toBeTruthy()
      expect(within(beta).queryByRole('button', { name: /^Approve$/i })).toBeNull()
    }
    await closeDetails(user)

    // 2. Refuse Approve on 3rd clip (Clip Gamma) -> stays Held with Approve button
    let gamma = await openDetails(user, 'Clip Gamma')
    await user.click(within(gamma).getByRole('button', { name: /^Approve$/i }))
    await settle(60)
    expect(text()).toContain('Bot refused clip state change.')
    expect(stateFilterCount('Held')).toBe(1)
    expect(stateFilterCount('Ready')).toBe(2)
    // the open details, and the details opened afresh, both show what the bot still has
    for (const fresh of [false, true]) {
      if (fresh) {
        await closeDetails(user)
        gamma = await openDetails(user, 'Clip Gamma')
      }
      expect(within(gamma).getByRole('button', { name: /^Approve$/i })).toBeTruthy()
      expect(within(gamma).queryByRole('button', { name: /^Hold$/i })).toBeNull()
    }
    await closeDetails(user)

    // 3. Refuse Retry on failed clip (Clip Delta) -> stays in Problems with Retry button
    let delta = await openDetails(user, 'Clip Delta')
    await user.click(within(delta).getByRole('button', { name: /^Retry$/i }))
    await settle(60)
    expect(text()).toContain('Bot refused clip state change.')
    expect(stateFilterCount('Problems')).toBe(1)
    // the open details, and the details opened afresh, both show what the bot still has
    for (const fresh of [false, true]) {
      if (fresh) {
        await closeDetails(user)
        delta = await openDetails(user, 'Clip Delta')
      }
      expect(within(delta).getByRole('button', { name: /^Retry$/i })).toBeTruthy()
    }
    await closeDetails(user)

    // 4. Refuse Send to bot on local clip choosing 3rd account (acc3) -> stays Not posted (Ready count still 2)
    const local = await openDetails(user, 'Local Refusal Clip')
    const locSel = within(local).getByRole('combobox', { name: 'Account to queue for' }) as HTMLSelectElement
    await user.selectOptions(locSel, 'acc3')
    await user.click(within(local).getByRole('button', { name: /^Send to bot$/i }))
    await settle(60)
    expect(fake.of('clip-queue')).toHaveLength(1)
    expect(fake.flags(fake.of('clip-queue')[0].args)).toMatchObject({ account: 'acc3' })
    expect(text()).toContain('Account queue is full.')
    await closeDetails(user)
    expect(stateFilterCount('Ready')).toBe(2)
    expect(card('Local Refusal Clip')).toBeTruthy()

    // 5. Refuse caption-set & post-now on 2nd clip (Clip Beta) in detail sheet -> bot's real text remains after reopen, Post now stays enabled
    let d = await openDetails(user, 'Clip Beta')
    const titleIn = within(d).getByLabelText(/title/i) as HTMLInputElement
    await user.clear(titleIn)
    await user.type(titleIn, 'Unsaved Refused Title')
    await user.click(within(d).getByRole('button', { name: /save caption/i }))
    await settle(60)
    expect(text(d)).toContain('Bot refused caption edit.')
    expect(text(d)).toContain('Your new text is saved first')

    // Reopen sheet -> shows what bot still has (Bot Title Two / Bot Caption Two)
    await user.keyboard('{Escape}')
    await settle(30)
    d = await openDetails(user, 'Clip Beta')
    expect((within(d).getByLabelText(/title/i) as HTMLInputElement).value).toBe('Bot Title Two')
    expect((within(d).getByPlaceholderText(/post caption/i) as HTMLTextAreaElement).value).toBe('Bot Caption Two')

    // Refuse post-now -> error shown, Post now remains enabled, and both account dropdowns stay on what the bot has (acc1)
    const nextAccSel = within(d).getByRole('combobox', { name: 'Account to post next on' }) as HTMLSelectElement
    const accSel = within(d).getByRole('combobox', { name: 'Account for Post now' }) as HTMLSelectElement
    expect(nextAccSel.value).toBe('acc1')
    const postNowBtn = within(d).getByRole('button', { name: /post now/i }) as HTMLButtonElement
    await user.click(postNowBtn)
    await settle(60)
    const expectedSha = fakeRenderSha256('/tmp/made-up/clips/clip_01.mp4', 'hash-v1')
    expect(fake.of('post-now')).toHaveLength(1)
    expect(fake.flags(fake.of('post-now')[0].args)).toEqual({
      clip: 'cl_2',
      account: 'acc1',
      'render-sha256': expectedSha
    })
    expect(text(d)).toContain('Not posted: Quiet hours active for account.')
    expect(within(d).getByRole('button', { name: /^retry$/i })).toBeTruthy()
    expect(postNowBtn.disabled).toBe(false)
    expect(accSel.value).toBe('acc1')
    expect(nextAccSel.value).toBe('acc1')
  })
})

describe('Point 4: Appeals refusals keep bot state for text, send, and skip (2nd and 3rd appeals)', () => {
  it('keeps 2nd and 3rd appeals unchanged on refused draft save, refused send, and refused Do not appeal', async () => {
    const items = [
      makeAppealItem({ submission_id: 'ap_1', clip_title: 'Appeal One', draft: 'Bot draft one.' }),
      makeAppealItem({ submission_id: 'ap_2', clip_title: 'Appeal Two', draft: 'Bot draft two.' }),
      makeAppealItem({ submission_id: 'ap_3', clip_title: 'Appeal Three', draft: 'Bot draft three.' })
    ]

    const { user } = await open({}, fake => {
      withAccounts(THREE_ACCOUNTS)(fake)
      fake.state.desk = makeBaseDesk()
      installUxBBridge(fake, { appeals: { items } })
      fake.answers['appeal-draft-set'] = () => ({ ok: false, code: 'refused', error: 'Draft save rejected by bot.' })
      fake.answers['appeal-send'] = () => ({ ok: false, code: 'refused', error: 'Daily appeal limit reached.' })
      fake.answers['appeal-skip'] = () => ({ ok: false, code: 'refused', error: 'Could not mark appeal skipped.' })
    })
    await goTab(user, 'Appeals')
    await settle(70)

    expect(text()).toContain('Waits for you: 3')

    // 1. Refuse appeal-draft-set on 2nd appeal (Appeal Two) -> error shown, reopening shows bot's original draft
    const card2 = screen.getByText('Appeal Two').closest('article, li') as HTMLElement
    await user.click(within(card2).getByRole('button', { name: /^Edit draft$/i }))
    await settle(50)
    let d = dialog()!
    const box = within(d).getByRole('textbox') as HTMLTextAreaElement
    await user.clear(box)
    await user.type(box, 'Refused new draft text.')
    await user.click(within(d).getByRole('button', { name: /save draft|save/i }))
    await settle(50)
    expect(text(d)).toContain('Draft save rejected by bot.')

    // Close and reopen Appeal Two -> displays what bot still has ("Bot draft two.")
    await user.keyboard('{Escape}')
    await settle(30)
    await user.click(screen.getByRole('button', { name: /Appeal Two.*Made Up Founder Show/i }))
    await settle(50)
    d = dialog()!
    expect(text(d)).toContain('Bot draft two.')
    expect(text(d)).not.toContain('Refused new draft text.')
    await user.keyboard('{Escape}')
    await settle(30)

    // 2. Refuse appeal-send on 2nd appeal -> stays Waits for you: 3 with Send appeal still available
    await user.click(within(card2).getByRole('button', { name: /^Send appeal$/i }))
    await settle(40)
    await user.click(within(dialog()!).getByRole('button', { name: /send appeal|confirm/i }))
    await settle(60)
    expect(text()).toContain('Daily appeal limit reached.')
    expect(text()).toContain('Waits for you: 3')
    expect(within(screen.getByText('Appeal Two').closest('article, li') as HTMLElement).getByRole('button', { name: /^Send appeal$/i })).toBeTruthy()

    // 3. Refuse appeal-skip on 3rd appeal (Appeal Three) -> stays Waits for you: 3 with Do not appeal still present
    const card3 = screen.getByText('Appeal Three').closest('article, li') as HTMLElement
    await user.click(within(card3).getByRole('button', { name: /^Do not appeal$/i }))
    await settle(60)
    expect(text()).toContain('Could not mark appeal skipped.')
    expect(text()).toContain('Waits for you: 3')
    expect(within(screen.getByText('Appeal Three').closest('article, li') as HTMLElement).getByRole('button', { name: /^Do not appeal$/i })).toBeTruthy()
  })
})

describe('Point 4: ClipEditor refusals keep bot state for account (Send to bot), text (caption-set), and post-now', () => {
  it('keeps ClipEditor controls on bot state after refused clip-queue, refused caption-set, and refused post-now', async () => {
    const job: JobSummary = {
      id: 'job_ed_ref',
      title: 'Editor Refusal Session',
      ingested: true,
      rendered: true,
      source: '/tmp/made-up/edref.mp4',
      status: 'done',
      started_at: atMinutesAgo(15)
    }
    const results: JobResults = {
      job_id: job.id,
      dir: `/tmp/made-up/${job.id}`,
      ingest: { title: job.title!, media_path: job.source!, heatmap: null, probe: { duration_sec: 120, width: 1920, height: 1080 } },
      score: {
        clips: [
          { start: 5, end: 30, score: 8.5, best_platform: 'youtube', platform_scores: { youtube: 8.5 }, subscores: {}, adjustments: [], signals_fired: [], signals_missing: [], confidence: 'high', summary: 'Editor Clip One', arousal_pct: 75, heatmap_pct: null, curve_score: 8.0, music: null }
        ],
        llm_mode: 'publik',
        model: 'made-up',
        scored_count: 1
      },
      render: {
        outputs: [{ clip: 0, path: '/tmp/made-up/clips/edref_01.mp4', score: 8.5, best_platform: 'youtube', duration: 25, words: 50, event_tags: 0 }],
        emoji_ok: true,
        caption_preset: 'classic'
      },
      events: null,
      candidates: null
    }
    const ctx = makeEditContext({ edit: makeDefaultEditState() })

    // A. Local clip in ClipEditor: Send to <account> refused -> Post tab stays hidden, button remains enabled
    const r1 = await open({}, fake => {
      withAccounts(THREE_ACCOUNTS)(fake)
      fake.state.desk = makeBaseDesk()
      installUxBBridge(fake, { jobs: [job], jobResults: { [job.id]: results }, editContexts: { [`${job.id}:0`]: ctx, [job.id]: ctx } })
      fake.answers['clip-queue'] = () => ({ ok: false, code: 'refused', error: 'Queue rejected for account.' })
    })
    await goTab(r1.user, 'Studio')
    await settle(60)
    await r1.user.click(screen.getByRole('button', { name: /^Editor Refusal Session/i }))
    await settle(80)

    const sendBtn = screen.getByRole('button', { name: /send to first channel/i }) as HTMLButtonElement
    await r1.user.click(sendBtn)
    await settle(60)
    expect(text()).toContain('Queue rejected for account.')
    expect(screen.queryByRole('tab', { name: /^Post$/i })).toBeNull()
    expect(sendBtn.disabled).toBe(false)
    cleanup()

    // B. Bot clip in ClipEditor Post tab: caption-set refused & post-now refused
    const r2 = await open({}, fake => {
      withAccounts(THREE_ACCOUNTS)(fake)
      fake.state.desk = makeBaseDesk({
        stored_clips: [{ clip_id: 'ed_bot_1', title: 'Bot Editor Clip', account: 'acc1', platform: 'youtube', state: 'ready', editable: true, job_id: job.id, clip_index: 0 }]
      })
      installUxBBridge(fake, {
        jobs: [job],
        jobResults: { [job.id]: results },
        editContexts: { [`${job.id}:0`]: ctx, [job.id]: ctx },
        captions: {
          ed_bot_1: { clip_id: 'ed_bot_1', platform: 'youtube', title: 'Bot Kept Title', caption: 'Bot Kept Caption', title_limit: 80, caption_limit: 200, caption_limits: { youtube: 200 }, ad_label: '#ad', problems: [] }
        }
      })
      // the details ask the bot which local video this clip is; the bot names this job
      fake.answers['clip-job'] = () => ({ ok: true, job_id: job.id, clip_index: 0, path: '/tmp/made-up/clips/edref_01.mp4' })
      fake.answers['caption-set'] = () => ({ ok: false, code: 'refused', error: 'Editor caption save denied.' })
      fake.answers['post-now'] = () => ({ ok: false, code: 'refused', error: 'Editor post denied by bot.' })
    })
    await goTab(r2.user, 'Clips')
    await settle(60)
    const editable = await openDetails(r2.user, 'Bot Editor Clip')
    await r2.user.click(within(editable).getByRole('button', { name: /^Open in editor$/i }))
    await settle(80)
    await r2.user.click(screen.getByRole('tab', { name: /^Post$/i }))
    await settle(60)

    const panel = screen.getByRole('region', { name: /post caption and publishing/i })
    const titleIn = within(panel).getByLabelText(/title/i) as HTMLInputElement
    const postNowBtn = within(panel).getByRole('button', { name: /post now/i }) as HTMLButtonElement

    // Refuse save during Post now -> nothing posted, unsaved notice remains, Post now stays enabled
    await r2.user.clear(titleIn)
    await r2.user.type(titleIn, 'Rejected Editor Title')
    await r2.user.click(postNowBtn)
    await settle(60)
    expect(text(panel)).toContain('Editor caption save denied.')
    expect(text(panel)).toContain('Your new text is saved first')
    expect(r2.fake.of('post-now')).toHaveLength(0)
    expect(postNowBtn.disabled).toBe(false)

    // Restore original title (no unsaved text), refuse post-now -> Post now stays enabled and account matches bot (acc1)
    await r2.user.clear(titleIn)
    await r2.user.type(titleIn, 'Bot Kept Title')
    const accSel = within(panel).getByRole('combobox', { name: 'Account for Post now' }) as HTMLSelectElement
    await r2.user.click(postNowBtn)
    await settle(60)
    const expectedSha = fakeRenderSha256('/tmp/made-up/clips/clip_01.mp4', 'hash-v1')
    expect(r2.fake.of('post-now')).toHaveLength(1)
    expect(r2.fake.flags(r2.fake.of('post-now')[0].args)).toEqual({
      clip: 'ed_bot_1',
      account: 'acc1',
      'render-sha256': expectedSha
    })
    expect(text(panel)).toContain('Not posted: Editor post denied by bot.')
    expect(within(panel).getByRole('button', { name: /^retry$/i })).toBeTruthy()
    expect(postNowBtn.disabled).toBe(false)
    expect(accSel.value).toBe('acc1')
  })
})
