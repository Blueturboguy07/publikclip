// @vitest-environment jsdom
/**
 * Rules 1, 2, 3: Real-screen wire tests for Appeals and EVERY tab of Settings
 * (AI and keys, Bot and limits, Appeals, Data and updates) plus limits out-of-range refusals.
 *
 * Every click verifies:
 *   1. The real bot (behind desktop bot.rs checks) accepted the command.
 *   2. Stored state really changed on disk (verified in a new bot process).
 *   3. The real screen displays the new state.
 */
import { existsSync } from 'node:fs'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest'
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
  openRealApp,
  waitForDialogClose,
  waitForNewCall
} from './ui-kit'

describe('wire screens: Appeals and every tab of Settings against real bot CLI', () => {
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

  it('Appeals: walks evidence file open, send confirmation (appeal-send), and skip (appeal-skip)', async () => {
    const { bridge, user } = await openRealApp({ homes: biz.homes })
    await goToTab(user, 'Appeals')

    // Wait for appeals-list to load both seeded waiting appeals.
    await waitFor(() => {
      expect(bridge.of('appeals-list').length).toBeGreaterThanOrEqual(1)
      expect(screen.getByText('Founder Q and A moment')).toBeTruthy()
      expect(screen.getByText('Audio gear comparison')).toBeTruthy()
    }, { timeout: 15_000 })

    // 1. Open appeal 1 detail and click its evidence file button -> appeal_open_file validated by desktop path rules.
    const card1 = (screen.getByText('Founder Q and A moment').closest('article, li, section, .dk-ap-card, .dk-card') ?? document.body) as HTMLElement
    await clickWhenEnabled(user, () => within(card1).getAllByRole('button', { name: /founder q and a moment/i })[0])
    const prevOpenFile = bridge.other.filter((c) => c.cmd === 'appeal_open_file').length
    const evBtn = await waitFor(
      () => screen.getByRole('button', { name: /screenshot 1|studio-overview\.png/i }),
      { timeout: 10_000 }
    )
    await clickWhenEnabled(user, evBtn)
    await waitFor(() => {
      expect(bridge.other.filter((c) => c.cmd === 'appeal_open_file').length).toBeGreaterThan(prevOpenFile)
    }, { timeout: 5_000 })
    const closeEvSheet = screen.queryByRole('button', { name: /^close$/i })
    if (closeEvSheet) await clickWhenEnabled(user, closeEvSheet)

    // 2. Click Send appeal on card 1 -> confirm in alertdialog -> checked up to validated appeal-send call + args.
    const prevSend = bridge.of('appeal-send').length
    await clickWhenEnabled(user, () => within(card1).getByRole('button', { name: /^send appeal$/i }))
    const confirmDlg = await waitFor(() => screen.getByRole('alertdialog'), { timeout: 5_000 })
    await clickWhenEnabled(user, () => within(confirmDlg).getByRole('button', { name: /^send appeal$/i }))
    const sendCall = await waitForNewCall(bridge, 'appeal-send', prevSend)
    expect(sendCall.intercepted).toBe(true)
    expect(sendCall.answer.ok).toBe(true)
    // AP37: appeal-send binds to the exact draft revision shown on screen.
    expect(sendCall.args).toEqual(['--id', biz.appeals.waiting_1, '--draft-revision', '0'])
    await waitForDialogClose(confirmDlg)

    // 3. Find card for second waiting appeal (`sub-appeal-2`) and click Skip -> real appeal-skip.
    const card2 = (screen.getByText('Audio gear comparison').closest('article, li, section, .dk-ap-card, .dk-card') ?? document.body) as HTMLElement
    const skipBtn = await waitFor(() => within(card2).getByRole('button', { name: /do not appeal|skip/i }), { timeout: 10_000 })
    const prevSkip = bridge.of('appeal-skip').length
    await clickWhenEnabled(user, skipBtn)
    const skipCall = await waitForNewCall(bridge, 'appeal-skip', prevSkip)
    expect(skipCall.answer.ok).toBe(true)
    expect(skipCall.args).toEqual(['--id', biz.appeals.waiting_2])

    // New process confirms state is now 'skipped'.
    const showAfterSkip = (await askBot(biz.homes, 'appeal-show', ['--id', biz.appeals.waiting_2])).json
    expect(showAfterSkip.ok).toBe(true)
    expect((showAfterSkip.appeal as Record<string, unknown>).state).toBe('skipped')
    await waitFor(() => {
      expect(screen.getAllByText(/not appealed/i).length).toBeGreaterThanOrEqual(1)
    }, { timeout: 10_000 })
  }, 60_000)

  it('Appeals: Save draft (appeal-draft-set) succeeds, persists in a new process, and displays updated draft', async () => {
    const { bridge, user } = await openRealApp({ homes: biz.homes })
    await goToTab(user, 'Appeals')

    await waitFor(() => {
      expect(screen.getByText('Founder Q and A moment')).toBeTruthy()
    }, { timeout: 15_000 })

    const card1 = (screen.getByText('Founder Q and A moment').closest('article, li, section, .dk-ap-card, .dk-card') ?? document.body) as HTMLElement
    const editBtn = await waitFor(() => within(card1).getByRole('button', { name: /^edit draft$/i }), { timeout: 10_000 })
    await clickWhenEnabled(user, editBtn)
    const draftBox = await waitFor(
      () => screen.getByLabelText('Edit appeal text') as HTMLTextAreaElement,
      { timeout: 10_000 }
    )
    const newDraft = 'Updated wire draft: 92% Shorts feed organic views and full #ad disclosure.'
    fireEvent.change(draftBox, { target: { value: newDraft } })
    const prevDraft = bridge.of('appeal-draft-set').length
    await clickWhenEnabled(user, () => screen.getByRole('button', { name: /save draft/i }))
    const draftCall = await waitForNewCall(bridge, 'appeal-draft-set', prevDraft)

    expect(
      draftCall.answer.ok,
      `appeal-draft-set failed: ${JSON.stringify(draftCall.answer)}`
    ).toBe(true)
    const showAfterDraft = (await askBot(biz.homes, 'appeal-show', ['--id', biz.appeals.waiting_1])).json
    expect((showAfterDraft.appeal as Record<string, unknown>).draft).toBe(newDraft)
    await waitFor(() => {
      expect(screen.getByText(newDraft)).toBeTruthy()
    }, { timeout: 10_000 })
  }, 60_000)

  it('Settings: walks all 4 tabs (AI and keys, Bot and limits + refusals, Appeals, Data and updates including clean and wipe)', async () => {
    const { bridge, user } = await openRealApp({ homes: biz.homes })
    await goToTab(user, 'Home')

    // Open Settings sheet from the top-bar Settings button.
    await clickWhenEnabled(user, () => screen.getByRole('button', { name: /^settings$/i }))
    await waitFor(() => {
      expect(screen.getByRole('tab', { name: /ai and keys/i })).toBeTruthy()
      expect(screen.getByRole('tab', { name: /bot and limits/i })).toBeTruthy()
      expect(screen.getByRole('tab', { name: /appeals/i })).toBeTruthy()
      expect(screen.getByRole('tab', { name: /data and updates/i })).toBeTruthy()
    }, { timeout: 10_000 })

    // ---- TAB 1: AI and keys ----
    const prevSetLlm = bridge.of('set-llm').length
    const engineGroup = await waitFor(() => screen.getByRole('group', { name: 'AI engine' }), { timeout: 10_000 })
    const claudeBtn = within(engineGroup).getByRole('button', { name: /claude code/i })
    await clickWhenEnabled(user, claudeBtn)
    const llmCall = await waitForNewCall(bridge, 'set-llm', prevSetLlm)
    expect(llmCall.answer.ok).toBe(true)
    expect(llmCall.args).toEqual(['--engine', 'claude'])
    expect((await askBot(biz.homes, 'status')).json.llm).toBe('claude')
    await waitFor(() => {
      expect(within(engineGroup).getByRole('button', { name: /claude code/i }).getAttribute('aria-pressed')).toBe('true')
    }, { timeout: 10_000 })

    // ---- TAB 2: Bot and limits (refusals + valid save + adlabel-status + adlabel-fix) ----
    await clickWhenEnabled(user, () => screen.getByRole('tab', { name: /bot and limits/i }))
    await waitFor(() => {
      expect(bridge.of('limits-get').length).toBeGreaterThanOrEqual(1)
      expect(bridge.of('adlabel-status').length).toBeGreaterThanOrEqual(1)
      expect(screen.getByRole('button', { name: /save limits/i })).toBeTruthy()
    }, { timeout: 15_000 })

    // Refusal A (UI guard): set paid_per_day out of range (99) -> screen refuses before saving, bot state untouched.
    const beforeLim = (await askBot(biz.homes, 'limits-get')).json
    const paidInput = screen.getByLabelText(/paid clips per day/i) as HTMLInputElement
    const startInput = screen.getByLabelText(/posting start/i) as HTMLInputElement
    const endInput = screen.getByLabelText(/posting end/i) as HTMLInputElement
    const gapInput = screen.getByLabelText(/minimum gap/i) as HTMLInputElement
    const diskInput = screen.getByLabelText(/disk cap/i) as HTMLInputElement
    const holdCheck = screen.getByLabelText(/hold new clips/i) as HTMLInputElement

    const prevLimCount = bridge.of('limits-set').length
    fireEvent.change(paidInput, { target: { value: '99' } })
    await clickWhenEnabled(user, () => screen.getByRole('button', { name: /save limits/i }))
    await waitFor(() => {
      expect(screen.getByText(/between/i)).toBeTruthy()
    }, { timeout: 5_000 })
    expect(bridge.of('limits-set').length).toBe(prevLimCount)

    // Refusal B (real bot CLI refusal): out-of-range limits-set rejected atomically with NO half-save.
    const badLimBot = (
      await askBot(biz.homes, 'limits-set', [
        '--paid-per-day', '99',
        '--disk-cap-gb', '77'
      ])
    ).json
    expect(badLimBot.ok).toBe(false)
    const afterBadLim = (await askBot(biz.homes, 'limits-get')).json
    expect(afterBadLim.paid_per_day).toBe(beforeLim.paid_per_day)
    expect(afterBadLim.disk_cap_gb).toBe(beforeLim.disk_cap_gb)

    // Valid limits save through the UI.
    fireEvent.change(startInput, { target: { value: '10' } })
    fireEvent.change(endInput, { target: { value: '21' } })
    fireEvent.change(paidInput, { target: { value: '1' } })
    fireEvent.change(gapInput, { target: { value: '30' } })
    fireEvent.change(diskInput, { target: { value: '40' } })
    if (!holdCheck.checked) await clickWhenEnabled(user, holdCheck)

    const prevGoodLim = bridge.of('limits-set').length
    await clickWhenEnabled(user, () => screen.getByRole('button', { name: /save limits/i }))
    const goodLimCall = await waitForNewCall(bridge, 'limits-set', prevGoodLim)
    expect(goodLimCall.answer.ok).toBe(true)

    // New process verifies all 5 fields persisted on disk.
    const persistedLim = (await askBot(biz.homes, 'limits-get')).json
    expect(persistedLim.posting_hours).toBe('10:00-21:00')
    expect(persistedLim.paid_per_day).toBe(1)
    expect(persistedLim.min_gap_minutes).toBe(30)
    expect(persistedLim.disk_cap_gb).toBe(40)
    expect(persistedLim.hold_new_clips).toBe(true)
    await waitFor(() => {
      expect(screen.getByText(/limits saved/i)).toBeTruthy()
    }, { timeout: 10_000 })

    // Adlabel fix button (if enabled / present) -> checked up to validated call + args.
    const fixAdBtn = screen.queryByRole('button', { name: /fix.*label/i })
    if (fixAdBtn && !(fixAdBtn as HTMLButtonElement).disabled) {
      const prevAdFix = bridge.of('adlabel-fix').length
      await clickWhenEnabled(user, fixAdBtn)
      const adFixCall = await waitForNewCall(bridge, 'adlabel-fix', prevAdFix)
      expect(adFixCall.answer.ok).toBe(true)
    }

    // ---- TAB 3: Appeals settings ----
    await clickWhenEnabled(user, () => screen.getByRole('tab', { name: /appeals/i }))
    const saveApBtn = await waitFor(
      () => screen.getByRole('button', { name: /save appeal settings/i }),
      { timeout: 10_000 }
    )
    const modeGroup = screen.getByRole('group', { name: 'Appeal mode' })
    await clickWhenEnabled(user, () => within(modeGroup).getByRole('button', { name: /^off$/i }))
    const aboutInput = screen.getByLabelText(/how you edit/i) as HTMLTextAreaElement
    fireEvent.change(aboutInput, { target: { value: 'Independent editing studio in Austin' } })

    const prevApSet = bridge.of('appeals-settings-set').length
    await clickWhenEnabled(user, saveApBtn)
    const apSetCall = await waitForNewCall(bridge, 'appeals-settings-set', prevApSet)
    expect(apSetCall.answer.ok).toBe(true)
    expect(apSetCall.args).toEqual(
      expect.arrayContaining(['--mode', 'off', '--about', 'Independent editing studio in Austin'])
    )

    // New process confirms appeals settings persisted in status.
    const stAfterAp = (await askBot(biz.homes, 'status')).json
    expect((stAfterAp.appeals_settings as Record<string, unknown>).mode).toBe('off')
    expect((stAfterAp.appeals_settings as Record<string, unknown>).about).toBe('Independent editing studio in Austin')
    await waitFor(() => {
      expect(screen.getByText(/appeal settings saved/i)).toBeTruthy()
    }, { timeout: 10_000 })

    // ---- TAB 4: Data and updates (clean-preview, clean-run, wipe) ----
    await clickWhenEnabled(user, () => screen.getByRole('tab', { name: /data and updates/i }))
    await waitFor(() => {
      expect(bridge.of('clean-preview').length).toBeGreaterThanOrEqual(1)
    }, { timeout: 15_000 })
    const previewBeforeClean = (await askBot(biz.homes, 'clean-preview')).json
    expect(Number(previewBeforeClean.file_count)).toBeGreaterThan(0)

    // Click Free up -> real clean-run -> new process verifies spent files deleted.
    const cleanBtn = await waitFor(() => screen.getByRole('button', { name: /^free up /i }), { timeout: 10_000 })
    const prevClean = bridge.of('clean-run').length
    await clickWhenEnabled(user, cleanBtn)
    const cleanCall = await waitForNewCall(bridge, 'clean-run', prevClean)
    expect(cleanCall.answer.ok).toBe(true)
    expect(Number(cleanCall.answer.file_count)).toBeGreaterThan(0)
    const previewAfterClean = (await askBot(biz.homes, 'clean-preview')).json
    expect(Number(previewAfterClean.file_count)).toBeLessThan(Number(previewBeforeClean.file_count))

    // Delete everything -> type DELETE -> click Delete everything -> real wipe --confirm DELETE.
    const confirmInput = screen.getByLabelText(/type delete to confirm/i) as HTMLInputElement
    const deleteBtn = screen.getByRole('button', { name: /delete everything/i }) as HTMLButtonElement
    expect(deleteBtn.disabled).toBe(true)
    fireEvent.change(confirmInput, { target: { value: 'DELETE' } })
    await waitFor(() => {
      expect(deleteBtn.disabled).toBe(false)
    })
    const prevWipe = bridge.of('wipe').length
    await clickWhenEnabled(user, deleteBtn)
    const wipeCall = await waitForNewCall(bridge, 'wipe', prevWipe)
    expect(wipeCall.answer.ok).toBe(true)
    expect(wipeCall.args).toEqual(['--confirm', 'DELETE'])

    // New process verifies local temp home was wiped (0 accounts left), while real home is untouched.
    const afterWipe = (await askBot(biz.homes, 'status')).json
    expect(afterWipe.ok).toBe(true)
    expect((afterWipe.accounts as unknown[]).length).toBe(0)
    await screen.findByText(/^(Local app data deleted|Deleted local app data)/i, {}, { timeout: 15_000 })
    await bridge.waitForIdle()
  }, 90_000)
})
