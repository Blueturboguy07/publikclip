// @vitest-environment jsdom
/**
 * Rules 1, 2, 3: Real-screen wire tests for Clips, Clip Editor, and Refusals against the REAL bot CLI.
 *
 * Checks after every click:
 *   1. The real bot accepted the command through desktop bot.rs checks.
 *   2. Stored state really changed on disk (verified in a new bot process).
 *   3. The real screen shows the updated state.
 */
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import {
  askBot,
  assertRealHomeUntouched,
  snapshotRealHome,
  type RealHomeSnapshot
} from './desktop-bridge'
import { seedSmallBusiness, type SeededBusiness } from './seed-business'
import {
  clickWhenEnabled,
  closeRealApp,
  goToTab,
  installJsdomPolyfills,
  openRealApp,
  openWireBridge,
  settle,
  waitForNewCall
} from './ui-kit'
import { closeDetails, openDetails, openMenu } from '../cards'

function storedById(statusJson: Record<string, unknown>, clipId: string): Record<string, unknown> | undefined {
  const desk = statusJson.desk as Record<string, unknown> | null
  const list = (desk?.stored_clips as Record<string, unknown>[] | undefined) ?? []
  return list.find((s) => s.clip_id === clipId)
}

function makeEditContext(clipPath: string) {
  const renderSha256 = createHash('sha256').update(readFileSync(clipPath)).digest('hex')
  return {
    ok: true,
    window: { start: 0, end: 20 },
    media_path: clipPath,
    probe: { width: 1080, height: 1920 },
    trajectory: null,
    edit: {
      start: 0,
      end: 20,
      caption_preset: 'clean',
      camera_mode: null,
      remove_dead_space: false,
      disabled_cuts: [],
      overlays: [],
      audio: []
    },
    words: [],
    rms: [],
    rms_grid: 0.1,
    events: [],
    auto_cuts: [],
    run_caption_preset: 'clean',
    has_saved_edit: false,
    rendered_path: clipPath,
    render_sha256: renderSha256,
    edit_hash: 'wire-hash-1',
    rendered_edit_hash: 'wire-hash-1',
    render_current: true
  }
}

describe('wire screens: Clips, Clip Editor, and Refusals against real bot CLI', () => {
  let beforeSnap: RealHomeSnapshot
  let biz: SeededBusiness

  beforeAll(() => {
    beforeSnap = snapshotRealHome()
    biz = seedSmallBusiness()
  }, 30_000)

  afterEach(closeRealApp)

  afterAll(() => {
    biz?.homes.cleanup()
    assertRealHomeUntouched(beforeSnap)
  })

  it('Clips: walks Approve, Hold, Post next, Retry, Drop, caption edit/clear, and Post now with fresh-process checks', async () => {
    const { bridge, user } = await openRealApp({
      homes: biz.homes,
      extraCommands: {
        edit_tool: async () => makeEditContext(biz.files.local_clip_a)
      }
    })
    await goToTab(user, 'Clips')

    // Wait for Clips rows to render from real bot status.
    await waitFor(() => {
      expect(screen.getAllByText('Check audio levels first').length).toBeGreaterThanOrEqual(1)
      expect(screen.getAllByText('Three habits for growth').length).toBeGreaterThanOrEqual(1)
      expect(screen.getAllByText('Host talks about focus').length).toBeGreaterThanOrEqual(1)
    }, { timeout: 15_000 })

    // 1. Approve held clip (`clip-held-1`) from its details -> clip-set --action approve.
    const prevApprove = bridge.of('clip-set').length
    const held = await openDetails(user, 'Check audio levels first')
    await clickWhenEnabled(user, () => within(held).getByRole('button', { name: /^approve$/i }))
    const appCall = await waitForNewCall(bridge, 'clip-set', prevApprove)
    expect(appCall.answer.ok).toBe(true)
    expect(appCall.args).toEqual(expect.arrayContaining(['--id', biz.clips.held, '--action', 'approve']))
    const afterApprove = (await askBot(biz.homes, 'status')).json
    expect(storedById(afterApprove, biz.clips.held)?.state).toBe('ready')
    await waitFor(() => {
      expect(within(held).queryByRole('button', { name: /^approve$/i })).toBeNull()
    }, { timeout: 10_000 })
    await closeDetails(user)

    // 2. Hold ready clip (`clip-ready-2`) -> clip-set --action hold.
    const prevHold = bridge.of('clip-set').length
    const ready2 = await openDetails(user, 'Three habits for growth')
    await clickWhenEnabled(user, () => within(ready2).getByRole('button', { name: /^hold$/i }))
    const holdCall = await waitForNewCall(bridge, 'clip-set', prevHold)
    expect(holdCall.answer.ok).toBe(true)
    expect(holdCall.args).toEqual(expect.arrayContaining(['--id', biz.clips.ready_second, '--action', 'hold']))
    const afterHold = (await askBot(biz.homes, 'status')).json
    expect(storedById(afterHold, biz.clips.ready_second)?.state).toBe('held')
    await waitFor(() => {
      expect(within(ready2).getByRole('button', { name: /^approve$/i })).toBeTruthy()
    }, { timeout: 10_000 })
    await closeDetails(user)

    // 3. Post next on ready clip (`clip-ready-1`) -> clip-set --action post_next.
    const prevNext = bridge.of('clip-set').length
    const ready1 = await openDetails(user, 'Host talks about focus')
    await clickWhenEnabled(user, () => within(ready1).getByRole('button', { name: /^post next$/i }))
    const nextCall = await waitForNewCall(bridge, 'clip-set', prevNext)
    expect(nextCall.answer.ok).toBe(true)
    expect(nextCall.args).toEqual(expect.arrayContaining(['--id', biz.clips.ready_editable, '--action', 'post_next']))
    expect(storedById((await askBot(biz.homes, 'status')).json, biz.clips.ready_editable)?.state).toBe('ready')
    await closeDetails(user)

    // 4. Retry failed clip (`clip-failed-1`) -> clip-set --action retry.
    const prevRetry = bridge.of('clip-set').length
    const failed = await openDetails(user, 'Upload timed out once')
    await clickWhenEnabled(user, () => within(failed).getByRole('button', { name: /^retry$/i }))
    const retryCall = await waitForNewCall(bridge, 'clip-set', prevRetry)
    expect(retryCall.answer.ok).toBe(true)
    expect(retryCall.args).toEqual(expect.arrayContaining(['--id', biz.clips.failed, '--action', 'retry']))
    const afterRetry = (await askBot(biz.homes, 'status')).json
    expect(storedById(afterRetry, biz.clips.failed)?.state).toBe('ready')
    await closeDetails(user)

    // 5. Drop unpaid ready clip (`clip-unpaid-ready`): details, three dots, "Drop...", confirm -> clip-set --action drop.
    const prevDrop = bridge.of('clip-set').length
    const unpaid = await openDetails(user, 'Channel intro teaser')
    const menu = await openMenu(user, unpaid)
    await user.click(menu.getByRole('menuitem', { name: 'Drop...' }))
    expect(bridge.of('clip-set')).toHaveLength(prevDrop)
    await clickWhenEnabled(user, () => within(within(unpaid).getByRole('group', { name: 'Drop clip' })).getByRole('button', { name: /^drop$/i }))
    const dropCall = await waitForNewCall(bridge, 'clip-set', prevDrop)
    expect(dropCall.answer.ok).toBe(true)
    expect(dropCall.args).toEqual(expect.arrayContaining(['--id', biz.clips.unpaid_ready, '--action', 'drop']))
    const afterDrop = (await askBot(biz.homes, 'status')).json
    const droppedRec = storedById(afterDrop, biz.clips.unpaid_ready)
    expect(droppedRec?.state).toBe('blocked')
    expect(String(droppedRec?.why ?? '')).toContain('dropped')
    await closeDetails(user)
    await waitFor(async () => {
      const d = await openDetails(user, 'Channel intro teaser')
      const held = within(d).queryByRole('button', { name: /^hold$/i })
      await closeDetails(user)
      expect(held).toBeNull()
    }, { timeout: 10_000 })

    // 6. Open detail sheet for `clip-ready-1` -> caption-get -> edit title & caption -> Save caption -> Clear caption -> Post now.
    const prevCapGet = bridge.of('caption-get').length
    await openDetails(user, 'Host talks about focus')
    const capGetCall = await waitForNewCall(bridge, 'caption-get', prevCapGet)
    expect(capGetCall.answer.ok).toBe(true)

    const capPanel = await waitFor(
      () => screen.getByRole('region', { name: 'Post caption and publishing' }),
      { timeout: 10_000 }
    )
    const titleInput = await waitFor(() => within(capPanel).getByLabelText('Title') as HTMLInputElement, { timeout: 10_000 })
    const captionInput = within(capPanel).getByLabelText('Caption') as HTMLTextAreaElement

    fireEvent.change(titleInput, { target: { value: 'Wire custom title' } })
    fireEvent.change(captionInput, { target: { value: 'Wire custom caption body #ad' } })
    const prevCapSet = bridge.of('caption-set').length
    await clickWhenEnabled(user, () => within(screen.getByRole('region', { name: 'Post caption and publishing' })).getByRole('button', { name: /save caption/i }))
    const capSetCall = await waitForNewCall(bridge, 'caption-set', prevCapSet)
    expect(capSetCall.answer.ok).toBe(true)
    expect(capSetCall.args).toEqual(
      expect.arrayContaining([
        '--id', biz.clips.ready_editable,
        '--title', 'Wire custom title',
        '--caption', 'Wire custom caption body #ad'
      ])
    )
    // Verify persisted in a new bot process.
    const persistedCap = (await askBot(biz.homes, 'caption-get', ['--id', biz.clips.ready_editable])).json
    expect(persistedCap.ok).toBe(true)
    expect(persistedCap.exact).toBe(true)
    expect(persistedCap.title).toBe('Wire custom title')
    expect(persistedCap.caption).toBe('Wire custom caption body #ad')
    await waitFor(() => {
      expect(within(capPanel).getByText(/caption saved/i)).toBeTruthy()
    }, { timeout: 10_000 })

    // Clear custom caption -> caption-set --clear.
    const prevCapClear = bridge.of('caption-set').length
    await clickWhenEnabled(user, () => within(screen.getByRole('region', { name: 'Post caption and publishing' })).getByRole('button', { name: /reset|clear/i }))
    const capClearCall = await waitForNewCall(bridge, 'caption-set', prevCapClear)
    expect(capClearCall.answer.ok).toBe(true)
    expect(capClearCall.args).toEqual(['--id', biz.clips.ready_editable, '--clear'])
    const clearedCap = (await askBot(biz.homes, 'caption-get', ['--id', biz.clips.ready_editable])).json
    expect(clearedCap.exact).toBe(false)
    await waitFor(() => {
      expect(within(capPanel).getByText(/reset to automatic caption/i)).toBeTruthy()
    }, { timeout: 10_000 })

    // Click Post now -> checked up to validated post-now call + args (no live publish!).
    const prevPostNow = bridge.of('post-now').length
    await clickWhenEnabled(user, () => within(screen.getByRole('region', { name: 'Post caption and publishing' })).getByRole('button', { name: /^post now$/i }))
    const postNowCall = await waitForNewCall(bridge, 'post-now', prevPostNow)
    expect(postNowCall.intercepted).toBe(true)
    expect(postNowCall.answer.ok).toBe(true)
    expect(postNowCall.args).toEqual(expect.arrayContaining(['--clip', biz.clips.ready_editable, '--account']))
    await screen.findByText(/^Posted\./i, {}, { timeout: 15_000 })
    await bridge.waitForIdle()
  }, 90_000)

  it('Clip Editor: Send to bot (clip-queue), caption save, and Queue for (clip-set post_next) persist in new processes', async () => {
    installJsdomPolyfills()
    vi.resetModules()

    const mockEditContext = makeEditContext

    const bridge = openWireBridge({
      homes: biz.homes,
      extraCommands: {
        edit_tool: async () => mockEditContext(biz.files.local_clip_a),
        audio_list: async () => [],
        audio_keys_status: async () => ({ freesound: false, pexels: false }),
        save_clip_edits: async () => ({ ok: true })
      }
    })
    const ClipEditor = (await import('../../src/components/ClipEditor')).default
    const user = userEvent.setup()

    // 1. Local Studio clip (clipId = null): click "Send to ..." -> real clip-queue -> persisted in new process.
    const { unmount } = render(
      <ClipEditor jobId="job-wire-1" clipIndex={0} clipId={null} onBack={() => {}} />
    )
    const sendBtn = await waitFor(
      () => screen.getByRole('button', { name: /^send to /i }),
      { timeout: 15_000 }
    )
    const prevQueue = bridge.of('clip-queue').length
    await clickWhenEnabled(user, sendBtn)
    const queueCall = await waitForNewCall(bridge, 'clip-queue', prevQueue)
    expect(queueCall.answer.ok).toBe(true)
    const queuedClipId = String(queueCall.answer.clip_id ?? '')
    expect(queuedClipId.length).toBeGreaterThan(0)
    expect(queueCall.args).toEqual(expect.arrayContaining(['--file', biz.files.local_clip_a, '--account']))

    // Verify new clip persisted in a brand new bot process.
    const afterQueue = (await askBot(biz.homes, 'status')).json
    expect(storedById(afterQueue, queuedClipId)).toBeDefined()
    await waitFor(() => {
      expect(screen.getByText(/sent to bot|queued/i)).toBeTruthy()
    }, { timeout: 10_000 })
    await bridge.waitForIdle()
    unmount()

    // 2. Existing bot clip (clipId = clip-ready-1): click "Queue for ..." -> real clip-set post_next + account.
    render(
      <ClipEditor jobId="job-wire-1" clipIndex={0} clipId={biz.clips.ready_editable} onBack={() => {}} />
    )
    const queueForBtn = await waitFor(
      () => screen.getByRole('button', { name: /^queue for /i }),
      { timeout: 15_000 }
    )
    const prevSet = bridge.of('clip-set').length
    await clickWhenEnabled(user, queueForBtn)
    const qfCall = await waitForNewCall(bridge, 'clip-set', prevSet)
    expect(qfCall.answer.ok).toBe(true)
    expect(qfCall.args).toEqual(
      expect.arrayContaining(['--id', biz.clips.ready_editable, '--action', 'post_next', '--account'])
    )
    // Verify caption panel inside ClipEditor also saves through real bot.
    const postTab = screen.queryByRole('button', { name: /^post$/i })
    if (postTab) {
      await clickWhenEnabled(user, postTab)
      const capPanel = await waitFor(
        () => screen.getByRole('region', { name: 'Post caption and publishing' }),
        { timeout: 10_000 }
      )
      const titleInput = await waitFor(() => within(capPanel).getByLabelText('Title') as HTMLInputElement, { timeout: 10_000 })
      const captionInput = within(capPanel).getByLabelText('Caption') as HTMLTextAreaElement
      fireEvent.change(titleInput, { target: { value: 'Editor saved title' } })
      fireEvent.change(captionInput, { target: { value: 'Editor saved caption #ad' } })
      const prevEdCap = bridge.of('caption-set').length
      await clickWhenEnabled(user, () => within(screen.getByRole('region', { name: 'Post caption and publishing' })).getByRole('button', { name: /save caption/i }))
      const edCapCall = await waitForNewCall(bridge, 'caption-set', prevEdCap)
      expect(edCapCall.answer.ok).toBe(true)
      const capCheck = (await askBot(biz.homes, 'caption-get', ['--id', biz.clips.ready_editable])).json
      expect(capCheck.title).toBe('Editor saved title')
      expect(capCheck.caption).toBe('Editor saved caption #ad')
      await within(capPanel).findByText('Caption saved.', {}, { timeout: 15_000 })
    }
    await bridge.waitForIdle()
  }, 60_000)

  it('Refusals: closed campaign, already-queued clip, missing file, and desktop allow-list rejects leave state untouched', async () => {
    installJsdomPolyfills()
    vi.resetModules()
    const bridge = openWireBridge({ homes: biz.homes })
    const { bot } = await import('../../src/api')

    const countStored = async () => {
      const st = (await askBot(biz.homes, 'status')).json
      return (((st.desk as Record<string, unknown>)?.stored_clips as unknown[]) ?? []).length
    }
    const beforeCount = await countStored()

    // 1. Campaign that closed -> real bot refuses with campaign_closed.
    const closedRes = await bot.clipQueue(biz.files.local_clip_b, biz.accounts.yt_main, {
      campaign: biz.campaigns.closed,
      title: 'Late submission'
    })
    expect(closedRes.ok).toBe(false)
    if (!closedRes.ok) expect(closedRes.code).toBe('campaign_closed')
    expect(await countStored()).toBe(beforeCount)

    // 2. File that is gone -> real bot refuses with file_missing.
    const goneRes = await bot.clipQueue(biz.files.missing_clip, biz.accounts.yt_main, {
      campaign: biz.campaigns.joined,
      title: 'Missing file clip'
    })
    expect(goneRes.ok).toBe(false)
    if (!goneRes.ok) expect(goneRes.code).toBe('file_missing')
    expect(await countStored()).toBe(beforeCount)

    // 3. Clip already queued -> first queue succeeds, second queue of same file on same account refused with already_queued.
    const firstQ = await bot.clipQueue(biz.files.local_clip_b, biz.accounts.yt_main, {
      campaign: biz.campaigns.joined,
      title: 'Unique clip B'
    })
    expect(firstQ.ok).toBe(true)
    const afterFirst = await countStored()
    expect(afterFirst).toBe(beforeCount + 1)

    const dupQ = await bot.clipQueue(biz.files.local_clip_b, biz.accounts.yt_main, {
      campaign: biz.campaigns.joined,
      title: 'Unique clip B duplicate'
    })
    expect(dupQ.ok).toBe(false)
    if (!dupQ.ok) expect(dupQ.code).toBe('already_queued')
    expect(await countStored()).toBe(afterFirst)

    // 4. Desktop bot.rs allow list refuses unknown verb and bad flags before calling bot.
    const { invoke } = await import('@tauri-apps/api/core')
    const badVerb = (await invoke('bot_app', { verb: 'rm-rf-everything', args: [] })) as Record<string, unknown>
    expect(badVerb.ok).toBe(false)
    expect(badVerb.code).toBe('bad_input')

    const badFlag = (await invoke('bot_app', {
      verb: 'clip-set',
      args: ['--id', biz.clips.ready_editable, '--action', 'hold', '--evil', '1']
    })) as Record<string, unknown>
    expect(badFlag.ok).toBe(false)
    expect(badFlag.code).toBe('bad_input')

    // Confirm no disallowed verb ever bypassed desktopCheckBotCall.
    expect(bridge.of('rm-rf-everything')[0]?.encoded).toBeNull()
  }, 60_000)
})
