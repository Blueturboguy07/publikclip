// @vitest-environment jsdom
// UX509 (Own footage panel) and UX510 (Clipster brief checklist and row approval) in CampaignSheet.
// Written strictly from docs/INVARIANTS.md and the visible screen.
import { cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import type { RawCampaign } from '../src/desk/types'
import {
  deferred,
  dialog,
  goTab,
  installUxBBridge,
  makeBaseDesk,
  open,
  settle,
  text,
  withAccounts
} from './ux-b-kit'

afterEach(cleanup)

function makeCamp(overrides: Partial<RawCampaign> = {}): RawCampaign {
  return {
    id: 'camp-clip-1',
    key: 'clipster:camp-clip-1',
    title: 'Clipster Creator Show',
    source: 'clipster',
    status: 'open',
    url: 'https://clipster.gg/c/creator-show',
    cpm: { youtube: 4.0, instagram: 4.5 },
    need: { youtube: 3000, instagram: 3000 },
    min_views: 3000,
    ready: 0,
    posted: 0,
    paused: false,
    closed: false,
    blocked: '',
    ...overrides
  }
}

async function openCampaigns(
  campaigns: RawCampaign[],
  opts: {
    deskSource?: 'local' | 'published'
    setupFake?: (fake: ReturnType<typeof installUxBBridge> extends never ? never : any) => void
  } = {}
) {
  const deskSource = opts.deskSource ?? 'local'
  const run = await open({}, (fake) => {
    withAccounts([{ id: 'acc1', platform: 'youtube', handle: 'Main Channel', state: 'connected', posting: true }])(fake)
    fake.state.desk = makeBaseDesk({
      campaigns,
      sources: { clipster: { live: campaigns.length } }
    })
    if (deskSource === 'published') {
      fake.answers['desk_read'] = () => ({ ok: true, source: 'published', status: fake.state.desk })
    }
    installUxBBridge(fake, {
      profit: { enabled: false, profile: 'max', ranking: [] }
    })
    opts.setupFake?.(fake)
  })
  await goTab(run.user, 'Campaigns')
  await settle(60)
  return run
}

async function openCampaignSheet(user: Awaited<ReturnType<typeof open>>['user'], title: string) {
  const items = [...document.querySelectorAll<HTMLElement>('ul.dk-rows > li')]
  const li = items.find((el) => (el.querySelector('strong')?.textContent ?? '').trim() === title)
  if (!li) throw new Error(`Campaign row not found: ${title}`)
  const mainBtn = li.querySelector<HTMLButtonElement>('button.dk-row-main') ?? within(li).getAllByRole('button')[0]
  await user.click(mainBtn)
  await waitFor(() => expect(dialog()).toBeTruthy())
  return dialog()!
}

describe('UX509 Own footage panel inside CampaignSheet', () => {
  it('paste a link, add via Enter with in-flight guard and Added status, then remove with Removing state and Removed status', async () => {
    const addDef = deferred<any>()
    const remDef = deferred<any>()
    const ytUrl = 'https://www.youtube.com/watch?v=dQw4w9WgXcQ'
    const camp = makeCamp({ id: 'camp-vyro-1', key: 'vyro:camp-vyro-1', title: 'Vyro Podcast', source: 'vyro' })

    const { user, fake } = await openCampaigns([camp], {
      setupFake: (f) => {
        f.answers['source-add'] = () => addDef.promise
        f.answers['source-remove'] = () => remDef.promise
      }
    })

    const dlg = await openCampaignSheet(user, 'Vyro Podcast')
    expect(within(dlg).getByText(/Add your own footage/i)).toBeTruthy()
    const input = within(dlg).getByRole('textbox') as HTMLInputElement
    const addBtn = within(dlg).getByRole('button', { name: /^Add$/i })

    await user.click(input)
    await user.paste(ytUrl)
    await user.keyboard('{Enter}')

    // In-flight: button reads "Checking..." and duplicate submits are blocked.
    await waitFor(() => {
      expect(within(dlg).getByRole('button', { name: /Checking\.\.\./i })).toBeTruthy()
    })
    await user.click(within(dlg).getByRole('button', { name: /Checking\.\.\./i }))
    expect(fake.of('source-add')).toHaveLength(1)
    expect(fake.of('source-add')[0].args).toEqual(
      expect.arrayContaining(['--campaign-id', 'camp-vyro-1', '--url', ytUrl])
    )

    addDef.resolve({ ok: true, campaign_id: 'camp-vyro-1', url: ytUrl, sources: [ytUrl] })
    await waitFor(() => {
      const statuses = within(dlg).getAllByRole('status')
      expect(statuses.some((s) => /Added/i.test(text(s)))).toBe(true)
    })
    expect(text(dlg)).toContain(ytUrl)
    expect(addBtn).toBeTruthy()

    // Remove link: button reads "Removing...", calls source-remove, announces "Removed", removes link.
    const removeBtn = within(dlg).getByRole('button', { name: /^Remove$/i })
    await user.click(removeBtn)
    await waitFor(() => {
      expect(within(dlg).getByRole('button', { name: /Removing\.\.\./i })).toBeTruthy()
    })
    expect(fake.of('source-remove')).toHaveLength(1)
    expect(fake.of('source-remove')[0].args).toEqual(
      expect.arrayContaining(['--campaign-id', 'camp-vyro-1', '--url', ytUrl])
    )

    remDef.resolve({ ok: true, campaign_id: 'camp-vyro-1', url: ytUrl, sources: [] })
    await waitFor(() => {
      const statuses = within(dlg).getAllByRole('status')
      expect(statuses.some((s) => /Removed/i.test(text(s)))).toBe(true)
    })
    expect(within(dlg).queryByRole('button', { name: /^Remove$/i })).toBeNull()
    expect(text(dlg)).not.toContain(ytUrl)
  })

  it('shows the bot plain error on a bad link or failing answer and never adds it', async () => {
    const camp = makeCamp({ id: 'camp-bad-1', key: 'vyro:camp-bad-1', title: 'Bad Link Show', source: 'vyro' })
    const { user, fake } = await openCampaigns([camp], {
      setupFake: (f) => {
        f.answers['source-add'] = () => ({
          ok: false,
          code: 'deleted_or_expired',
          error: 'Local path not found: /tmp/does-not-exist.mp4'
        })
      }
    })

    const dlg = await openCampaignSheet(user, 'Bad Link Show')
    const input = within(dlg).getByRole('textbox')
    await user.click(input)
    await user.paste('/tmp/does-not-exist.mp4')
    await user.click(within(dlg).getByRole('button', { name: /^Add$/i }))

    await waitFor(() => {
      const statuses = within(dlg).getAllByRole('status')
      expect(statuses.some((s) => text(s).includes('Local path not found: /tmp/does-not-exist.mp4'))).toBe(true)
    })
    expect(fake.of('source-add')).toHaveLength(1)
    expect(within(dlg).queryByRole('button', { name: /^Remove$/i })).toBeNull()
    expect(within(dlg).getAllByRole('status').every((s) => !/\bAdded\b/i.test(text(s)))).toBe(true)
  })

  it('handles very long URLs and ignores a late source-add answer after switching to another campaign', async () => {
    const lateDef = deferred<any>()
    const longUrl = `https://www.youtube.com/watch?v=longvideo123&list=${'a'.repeat(180)}&t=42s`
    const c1 = makeCamp({ id: 'camp-late-1', key: 'vyro:camp-late-1', title: 'First Show', source: 'vyro' })
    const c2 = makeCamp({ id: 'camp-late-2', key: 'vyro:camp-late-2', title: 'Second Show', source: 'vyro' })

    const { user } = await openCampaigns([c1, c2], {
      setupFake: (f) => {
        f.answers['source-add'] = (fl: Record<string, string>) => {
          if (fl['campaign-id'] === 'camp-late-1') return lateDef.promise
          return { ok: true, campaign_id: 'camp-late-2', url: longUrl, sources: [longUrl] }
        }
      }
    })

    // Start slow add on First Show, then close and open Second Show before it answers.
    const dlg1 = await openCampaignSheet(user, 'First Show')
    await user.click(within(dlg1).getByRole('textbox'))
    await user.paste('https://www.youtube.com/watch?v=stale111')
    await user.click(within(dlg1).getByRole('button', { name: /^Add$/i }))
    await user.keyboard('{Escape}')
    await waitFor(() => expect(dialog()).toBeNull())

    const dlg2 = await openCampaignSheet(user, 'Second Show')
    // Resolve First Show late answer while viewing Second Show.
    lateDef.resolve({
      ok: true,
      campaign_id: 'camp-late-1',
      url: 'https://www.youtube.com/watch?v=stale111',
      sources: ['https://www.youtube.com/watch?v=stale111']
    })
    await settle(60)
    expect(text(dlg2)).not.toContain('stale111')
    expect(within(dlg2).queryByRole('button', { name: /^Remove$/i })).toBeNull()

    // Add a very long URL on Second Show and verify it renders cleanly with Remove.
    await user.click(within(dlg2).getByRole('textbox'))
    await user.paste(longUrl)
    await user.click(within(dlg2).getByRole('button', { name: /^Add$/i }))
    await waitFor(() => {
      expect(within(dlg2).getByRole('button', { name: /^Remove$/i })).toBeTruthy()
    })
    expect(text(dlg2)).toContain(longUrl)
  })

  it('in published (other computer) read-only mode keeps links readable and disables input, Add, and Remove with the required notice', async () => {
    const existingUrl = 'https://www.youtube.com/watch?v=readonly123'
    const camp = makeCamp({
      id: 'camp-ro-1',
      key: 'vyro:camp-ro-1',
      title: 'Remote Bot Show',
      source: 'vyro',
      user_sources: [existingUrl]
    })

    const { user, fake } = await openCampaigns([camp], { deskSource: 'published' })
    const dlg = await openCampaignSheet(user, 'Remote Bot Show')

    expect(text(dlg)).toContain(existingUrl)
    expect(text(dlg)).toContain('Read-only here. Add or remove footage on the bot computer.')
    expect((within(dlg).getByRole('textbox') as HTMLInputElement).disabled).toBe(true)
    expect((within(dlg).getByRole('button', { name: /^Add$/i }) as HTMLButtonElement).disabled).toBe(true)
    const removeBtn = within(dlg).getByRole('button', { name: /^Remove$/i }) as HTMLButtonElement
    expect(removeBtn.disabled).toBe(true)
    expect(fake.of('source-add')).toHaveLength(0)
    expect(fake.of('source-remove')).toHaveLength(0)
  })
})

describe('UX510 Clipster brief checklist and row approval inside CampaignSheet', () => {
  it('renders non-empty buckets in order, hides empty groups, expands long Full text disclosure, and approves a stop with duplicate guard and reload', async () => {
    const longStopText =
      'Full brief requirement for TikTok and Reels: ' +
      'Every clip must keep the creator intro intact, include exact brand attribution in the caption, and never speed up spoken segments. '.repeat(3)
    const approveDef = deferred<any>()
    let approved = false

    const camp = makeCamp({ id: 'camp-cs-1', key: 'clipster:camp-cs-1', title: 'Clipster Brief Show', source: 'clipster' })
    const { user, fake } = await openCampaigns([camp], {
      setupFake: (f) => {
        f.answers['campaign-brief'] = () => ({
          ok: true,
          campaign_id: 'camp-cs-1',
          revision: 'rev-1',
          blocker: approved ? null : 'Needs approval on row 3',
          will_do: [{ row: 1, summary: 'Add #ad in caption', text: 'Add #ad in caption', platform: 'instagram' }],
          will_check: [],
          stops: approved
            ? []
            : [{ row: 3, summary: 'Keep spoken segments at normal speed', text: longStopText, platform: 'tiktok', approvable: true }],
          payout_risks: [{ row: 4, summary: 'Views under 5,000 do not pay', text: 'Views under 5,000 do not pay' }]
        })
        f.answers['campaign-brief-approve'] = () => approveDef.promise
      }
    })

    const dlg = await openCampaignSheet(user, 'Clipster Brief Show')
    await waitFor(() => expect(text(dlg)).toContain('What the brief asks'))

    // Non-empty groups rendered in order; empty "Will check" hidden.
    const body = text(dlg)
    expect(body).toContain('Will do')
    expect(body).not.toContain('Will check')
    expect(body).toContain('Stops')
    expect(body).toContain('Can cost the payout')
    expect(body.indexOf('Will do')).toBeLessThan(body.indexOf('Stops'))
    expect(body.indexOf('Stops')).toBeLessThan(body.indexOf('Can cost the payout'))
    expect(body).toContain('Add #ad in caption')
    expect(body).toContain('Keep spoken segments at normal speed')
    expect(body).toContain('Views under 5,000 do not pay')

    // Exactly one Full text disclosure (for the row where text != summary), revealing long text on demand.
    const fullTextBtns = within(dlg).getAllByText(/Full text/i)
    expect(fullTextBtns).toHaveLength(1)
    await user.click(fullTextBtns[0])
    await waitFor(() => expect(text(dlg)).toContain('Every clip must keep the creator intro intact'))

    // Exactly one Approve button (only on row.approvable === true).
    const approveBtns = within(dlg).getAllByRole('button', { name: /^Approve$/i })
    expect(approveBtns).toHaveLength(1)
    await user.click(approveBtns[0])
    // Duplicate click while in flight is blocked.
    const busyApprove = within(dlg).queryByRole('button', { name: /Approve|Approving/i })
    if (busyApprove) await user.click(busyApprove)
    expect(fake.of('campaign-brief-approve')).toHaveLength(1)
    expect(fake.of('campaign-brief-approve')[0].args).toEqual(
      expect.arrayContaining(['--id', 'camp-cs-1', '--revision', 'rev-1', '--row', '3'])
    )

    approved = true
    approveDef.resolve({ ok: true, campaign_id: 'camp-cs-1', revision: 'rev-1', row: 3 })
    await waitFor(() => {
      const statuses = within(dlg).getAllByRole('status')
      expect(statuses.some((s) => /Approved/i.test(text(s)))).toBe(true)
    })
    // Refreshed from campaign-brief: Stops is now empty and hidden.
    await waitFor(() => {
      expect(text(dlg)).not.toContain('Keep spoken segments at normal speed')
    })
    expect(fake.of('campaign-brief').length).toBeGreaterThanOrEqual(2)
  })

  it('reloads and announces when the brief revision changes during approval, and surfaces a failing campaign-brief answer', async () => {
    let rev = 'rev-old'
    const c1 = makeCamp({ id: 'camp-cs-stale', key: 'clipster:camp-cs-stale', title: 'Stale Brief Show', source: 'clipster' })
    const c2 = makeCamp({ id: 'camp-cs-err', key: 'clipster:camp-cs-err', title: 'Broken Brief Show', source: 'clipster' })

    const { user, fake } = await openCampaigns([c1, c2], {
      setupFake: (f) => {
        f.answers['campaign-brief'] = (fl: Record<string, string>) => {
          if (fl.id === 'camp-cs-err') {
            return { ok: false, code: 'bot_error', error: 'Brief storage unavailable right now.' }
          }
          return {
            ok: true,
            campaign_id: 'camp-cs-stale',
            revision: rev,
            will_do: [],
            will_check: [],
            stops: [{ row: 2, summary: rev === 'rev-old' ? 'Old stop rule' : 'Updated stop rule', text: rev === 'rev-old' ? 'Old stop rule' : 'Updated stop rule', approvable: true }],
            payout_risks: []
          }
        }
        f.answers['campaign-brief-approve'] = () => {
          rev = 'rev-new'
          return { ok: false, code: 'stale_revision', error: 'Revision changed' }
        }
      }
    })

    const dlg1 = await openCampaignSheet(user, 'Stale Brief Show')
    await waitFor(() => expect(text(dlg1)).toContain('Old stop rule'))
    await user.click(within(dlg1).getByRole('button', { name: /^Approve$/i }))

    await waitFor(() => {
      const statuses = within(dlg1).getAllByRole('status')
      expect(statuses.some((s) => text(s).includes('The brief changed. Reloaded the latest version.'))).toBe(true)
    })
    await waitFor(() => expect(text(dlg1)).toContain('Updated stop rule'))

    await user.keyboard('{Escape}')
    await waitFor(() => expect(dialog()).toBeNull())

    // Failing campaign-brief answer shows the bot error clearly.
    const dlg2 = await openCampaignSheet(user, 'Broken Brief Show')
    await waitFor(() => expect(text(dlg2)).toContain('Brief storage unavailable right now.'))
    expect(fake.of('campaign-brief').some((c) => c.args.includes('camp-cs-err'))).toBe(true)
  })

  it('never renders What the brief asks for a non-Clipster campaign, and ignores late campaign-brief answers after switching campaigns', async () => {
    const lateBrief = deferred<any>()
    const vyro = makeCamp({ id: 'camp-vyro-nobrief', key: 'vyro:camp-vyro-nobrief', title: 'Vyro No Brief', source: 'vyro' })
    const c1 = makeCamp({ id: 'camp-cs-a', key: 'clipster:camp-cs-a', title: 'Clipster A', source: 'clipster' })
    const c2 = makeCamp({ id: 'camp-cs-b', key: 'clipster:camp-cs-b', title: 'Clipster B', source: 'clipster' })

    const { user, fake } = await openCampaigns([vyro, c1, c2], {
      setupFake: (f) => {
        f.answers['campaign-brief'] = (fl: Record<string, string>) => {
          if (fl.id === 'camp-cs-a') return lateBrief.promise
          return {
            ok: true,
            campaign_id: 'camp-cs-b',
            revision: 'rev-b',
            will_do: [{ row: 1, summary: 'Rule belonging to B', text: 'Rule belonging to B' }],
            will_check: [],
            stops: [],
            payout_risks: []
          }
        }
      }
    })

    // Non-Clipster (Vyro): never shows "What the brief asks" and never calls campaign-brief.
    const dlgVyro = await openCampaignSheet(user, 'Vyro No Brief')
    await settle(60)
    expect(text(dlgVyro)).not.toContain('What the brief asks')
    expect(fake.of('campaign-brief')).toHaveLength(0)
    await user.keyboard('{Escape}')
    await waitFor(() => expect(dialog()).toBeNull())

    // Open Clipster A (slow brief), switch to Clipster B, then resolve A late -> A must not overwrite B.
    await openCampaignSheet(user, 'Clipster A')
    await user.keyboard('{Escape}')
    await waitFor(() => expect(dialog()).toBeNull())

    const dlgB = await openCampaignSheet(user, 'Clipster B')
    await waitFor(() => expect(text(dlgB)).toContain('Rule belonging to B'))

    lateBrief.resolve({
      ok: true,
      campaign_id: 'camp-cs-a',
      revision: 'rev-a',
      will_do: [{ row: 1, summary: 'STALE RULE FROM A', text: 'STALE RULE FROM A' }],
      will_check: [],
      stops: [],
      payout_risks: []
    })
    await settle(60)
    expect(text(dlgB)).toContain('Rule belonging to B')
    expect(text(dlgB)).not.toContain('STALE RULE FROM A')
  })

  it('in published (other computer) read-only mode renders requirement_checklist without calling campaign-brief and disables every Approve button', async () => {
    const camp = makeCamp({
      id: 'camp-cs-ro',
      key: 'clipster:camp-cs-ro',
      title: 'Remote Clipster Show',
      source: 'clipster',
      requirement_checklist: [
        { number: 1, category: 'construction', quote: 'Keep captions legible', reason: 'Keep captions legible' },
        { number: 2, category: 'review', quote: 'Approve sponsor mention', reason: 'Approve sponsor mention' }
      ]
    })

    const { user, fake } = await openCampaigns([camp], { deskSource: 'published' })
    const dlg = await openCampaignSheet(user, 'Remote Clipster Show')
    await settle(60)

    expect(fake.of('campaign-brief')).toHaveLength(0)
    expect(text(dlg)).toContain('What the brief asks')
    expect(text(dlg)).toContain('Read-only here. Approve brief rows on the bot computer.')
    expect(text(dlg)).toContain('Keep captions legible')
    expect(text(dlg)).toContain('Approve sponsor mention')
    const approveBtns = within(dlg).getAllByRole('button', { name: /^Approve$/i }) as HTMLButtonElement[]
    expect(approveBtns).toHaveLength(1)
    expect(approveBtns[0].disabled).toBe(true)
  })
})
