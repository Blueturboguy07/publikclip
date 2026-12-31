// @vitest-environment jsdom
// UX94: reading campaigns is not an error; busy mark ends with the newest action,
// not with an older one that finishes first.
// UX95: after Post now ends in posted or unknown, the clip list is read again right away.
import { act, cleanup, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  atMinutesAgo,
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
import type { RawStored } from '../src/desk/types'
import { card, openDetails } from './cards'

afterEach(cleanup)

describe('UX94 reading campaigns is not an error, and busy mark ends with the newest action', () => {
  it('while campaigns are being read and none are known, shows Loading campaigns instead of Campaign list unavailable', async () => {
    const scoutGate = deferred<any>()
    let scouted = false

    const { user } = await open({}, fake => {
      withAccounts([
        { id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }
      ])(fake)
      fake.state.desk = makeBaseDesk({ campaigns: undefined })
      installUxBBridge(fake)
      fake.answers['marketplace_campaigns'] = () => {
        if (!scouted) return { ok: false, error: 'Not cached yet' }
        return {
          ok: true,
          counts: { total: 1, contentrewards: 0, clipster: 1, vyro: 0, beast_games: 0 },
          campaigns: [
            {
              id: 'c_loaded',
              source: 'clipster',
              title: 'Loaded Founder Show',
              status: 'open',
              url: 'https://example.com/clipster/c_loaded',
              platforms: ['youtube'],
              cpm: 1.5,
              min_views: 1000
            }
          ]
        }
      }
      fake.answers['marketplace_scout'] = () => scoutGate.promise
    })

    await goTab(user, 'Campaigns')
    await settle(60)

    const refreshBtn = screen.getByRole('button', { name: /^Refresh campaigns$/i }) as HTMLButtonElement
    await user.click(refreshBtn)
    await settle(40)

    const bodyWhileLoading = text(document.querySelector('main'))
    expect(bodyWhileLoading).toMatch(/loading campaigns/i)
    expect(bodyWhileLoading).not.toMatch(/campaign list unavailable|unavailable/i)

    // Finish reading campaigns -> Loading campaigns clears and campaign appears
    await act(async () => {
      scouted = true
      scoutGate.resolve({
        ok: true,
        scouted: 1,
        counts: { total: 1, contentrewards: 0, clipster: 1, vyro: 0, beast_games: 0 },
        campaigns: [
          {
            id: 'c_loaded',
            source: 'clipster',
            title: 'Loaded Founder Show',
            status: 'open',
            url: 'https://example.com/clipster/c_loaded',
            platforms: ['youtube'],
            cpm: 1.5,
            min_views: 1000
          }
        ]
      })
    })
    await settle(60)

    const bodyAfter = text(document.querySelector('main'))
    expect(bodyAfter).toContain('Loaded Founder Show')
    expect(bodyAfter).not.toMatch(/loading campaigns/i)
  })

  it('two actions that end in the opposite order: busy mark stays on when older finishes first and ends when newer finishes', async () => {
    const checkGate = deferred<any>()
    const scoutGate = deferred<any>()
    let checkStarted = false
    let scoutStarted = false

    const { user } = await open({}, f => {
      withAccounts([
        { id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }
      ])(f)
      f.state.desk = makeBaseDesk({ campaigns: undefined })
      installUxBBridge(f, {
        connections: [
          { marketplace: 'contentrewards', status: 'connected', last_checked_at: atMinutesAgo(10) },
          { marketplace: 'clipster', status: 'connected', last_checked_at: atMinutesAgo(10) },
          { marketplace: 'vyro', status: 'connected', last_checked_at: atMinutesAgo(10) }
        ]
      })
      f.answers['marketplace_campaigns'] = () => ({ ok: false, error: 'Not cached yet' })
      f.answers['marketplace_scout'] = () => {
        scoutStarted = true
        return scoutGate.promise
      }
      const origResearchTool = f.answers['research_tool']
      f.answers['research_tool'] = (args: { args?: string[] }) => {
        const argv = args?.args ?? []
        if (argv[0] === 'connections' && argv.includes('--check')) {
          checkStarted = true
          return checkGate.promise
        }
        return origResearchTool(args)
      }
    })

    await goTab(user, 'Campaigns')
    await settle(60)

    // Open Platforms panel
    await user.click(screen.getByRole('button', { name: /platforms/i }))
    await settle(40)

    // Action 1 (older): Check login on first connected platform
    const checkBtns = screen.getAllByRole('button', { name: /^Check$/i }) as HTMLButtonElement[]
    await user.click(checkBtns[0])
    await settle(30)
    expect(checkStarted).toBe(true)

    // Action 2 (newer): Refresh campaigns -> marketplace_scout while Check is still in flight
    const refreshBtn = screen.getByRole('button', { name: /^Refresh campaigns$/i }) as HTMLButtonElement
    expect(refreshBtn.disabled).toBe(false)
    await user.click(refreshBtn)
    await settle(30)
    expect(scoutStarted).toBe(true)
    expect(refreshBtn.disabled).toBe(true)
    expect(text(document.querySelector('main'))).toMatch(/loading campaigns/i)

    // Resolve Action 1 (older: Check) FIRST while Action 2 (newer: Refresh campaigns) is still running
    await act(async () => {
      checkGate.resolve({
        ok: true,
        connections: [
          { marketplace: 'contentrewards', status: 'connected', last_checked_at: atMinutesAgo(0) },
          { marketplace: 'clipster', status: 'connected', last_checked_at: atMinutesAgo(10) },
          { marketplace: 'vyro', status: 'connected', last_checked_at: atMinutesAgo(10) }
        ]
      })
    })
    await settle(50)

    // UX94: Busy mark MUST stay on because Action 2 (newer) has not finished yet
    expect(refreshBtn.disabled).toBe(true)
    expect(text(document.querySelector('main'))).toMatch(/loading campaigns/i)

    // Resolve Action 2 (newer: Refresh campaigns) SECOND -> busy mark ends
    await act(async () => {
      scoutGate.resolve({
        ok: true,
        scouted: 0,
        counts: { total: 0, contentrewards: 0, clipster: 0, vyro: 0, beast_games: 0 },
        campaigns: []
      })
    })
    await settle(60)

    expect(refreshBtn.disabled).toBe(false)
    expect(text(document.querySelector('main'))).not.toMatch(/loading campaigns/i)
  })
})

describe('UX95 after Post now ends in posted or unknown, the clip list is read again right away', () => {
  async function setupReadyClip(postNowAnswer: Record<string, unknown>, afterDeskUpdate: (desk: any) => void) {
    let deskReads = 0
    let postedUpdated = false
    const stored: RawStored[] = [
      {
        clip_id: 'clip_pn_1',
        title: 'Post Now Target Clip',
        account: 'acc1',
        platform: 'youtube',
        state: 'ready',
        editable: false
      }
    ]
    const run = await open({}, fake => {
      withAccounts([
        { id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }
      ])(fake)
      fake.state.desk = makeBaseDesk({ stored_clips: stored })
      installUxBBridge(fake)

      fake.answers['desk_read'] = () => {
        deskReads += 1
        return { ok: true, source: 'local', status: JSON.parse(JSON.stringify(fake.state.desk)) }
      }
      fake.answers['post-now'] = () => {
        if (!postedUpdated) {
          postedUpdated = true
          afterDeskUpdate(fake.state.desk)
        }
        return postNowAnswer
      }
    })
    await goTab(run.user, 'Clips')
    await settle(60)
    return { ...run, getDeskReads: () => deskReads }
  }

  it('outcome = posted: re-reads the clip list right away and shows the posted clip', async () => {
    const { fake, user, getDeskReads } = await setupReadyClip(
      {
        ok: true,
        outcome: 'posted',
        clip_id: 'clip_pn_1',
        account_id: 'acc1',
        action: 'post-now',
        dry_run: false,
        post_id: 777,
        url: 'https://youtube.com/shorts/POSTED777',
        result: { posted: true }
      },
      desk => {
        desk.stored_clips = []
        desk.posts = [
          {
            id: 777,
            clip_id: 'clip_pn_1',
            title: 'Post Now Target Clip',
            account: 'acc1',
            platform: 'youtube',
            status: 'posted',
            url: 'https://youtube.com/shorts/POSTED777',
            posted_at: atMinutesAgo(0)
          }
        ]
        desk.recent_posts = [...desk.posts]
      }
    )

    await openDetails(user, 'Post Now Target Clip')
    await settle(60)

    const readsBefore = getDeskReads()
    const statusBefore = fake.of('status').length

    const btn = within(dialog()!).getByRole('button', { name: /^post now$/i }) as HTMLButtonElement
    await user.click(btn)
    await settle(80)

    expect(fake.of('post-now')).toHaveLength(1)
    expect(
      getDeskReads() > readsBefore || fake.of('status').length > statusBefore,
      'UX95: expected clip list to be re-read right away after Post now outcome=posted'
    ).toBe(true)
  })

  it('outcome = unknown: re-reads the clip list right away so the uncertain post is shown at once', async () => {
    const { fake, user, getDeskReads } = await setupReadyClip(
      {
        ok: true,
        outcome: 'unknown',
        reason: 'Browser closed before upload confirmation arrived.',
        clip_id: 'clip_pn_1',
        account_id: 'acc1',
        action: 'post-now',
        dry_run: false,
        post_id: 778,
        url: null,
        result: { posted: null }
      },
      desk => {
        desk.stored_clips = []
        desk.posts = [
          {
            id: 778,
            clip_id: 'clip_pn_1',
            title: 'Post Now Target Clip',
            account: 'acc1',
            platform: 'youtube',
            status: 'unknown',
            tried_at: atMinutesAgo(0)
          }
        ]
        desk.recent_posts = [...desk.posts]
      }
    )

    await openDetails(user, 'Post Now Target Clip')
    await settle(60)

    const readsBefore = getDeskReads()
    const statusBefore = fake.of('status').length

    const btn = within(dialog()!).getByRole('button', { name: /^post now$/i }) as HTMLButtonElement
    await user.click(btn)
    await settle(80)

    expect(fake.of('post-now')).toHaveLength(1)
    expect(
      getDeskReads() > readsBefore || fake.of('status').length > statusBefore,
      'UX95: expected clip list to be re-read right away after Post now outcome=unknown'
    ).toBe(true)

    await user.keyboard('{Escape}')
    await settle(40)
    expect(text(card('Post Now Target Clip'))).toMatch(/not confirmed|unconfirmed|unknown|uncertain/i)
  })
})
