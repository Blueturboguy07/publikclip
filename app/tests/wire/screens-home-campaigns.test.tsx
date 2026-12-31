// @vitest-environment jsdom
/**
 * Rules 1, 2, 3: Real-screen wire tests for Home and Campaigns against the REAL bot CLI.
 *
 * Every click verifies three things:
 *   1. The real bot (behind desktop bot.rs checks) accepted the command (`ok: true`).
 *   2. Stored state really changed on disk (verified by asking the bot in a NEW process).
 *   3. The real screen visibly displays the new state.
 *
 * Sign-in browser launch and daemon start are checked up to the validated call + args.
 */
import { screen, waitFor, within } from '@testing-library/react'
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest'
import {
  askBot,
  assertRealHomeUntouched,
  snapshotRealHome,
  type RealHomeSnapshot
} from './desktop-bridge'
import { seedSmallBusiness, type SeededBusiness } from './seed-business'
import {
  chooseRowMenu,
  clickWhenEnabled,
  closeRealApp,
  goToTab,
  openDialog,
  openRealApp,
  rowOf,
  settle,
  waitForDialogClose,
  waitForNewCall
} from './ui-kit'

describe('wire screens: Home and Campaigns against real bot CLI', () => {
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

  it('Home: walks every clickable account and bot action with fresh-process persistence checks', async () => {
    const { bridge, user } = await openRealApp({ homes: biz.homes })
    await goToTab(user, 'Home')

    // All 5 seeded accounts across 3 platforms render on Home.
    await waitFor(() => {
      expect(document.querySelectorAll('[data-account-id]').length).toBe(5)
    }, { timeout: 15_000 })

    // 1. Toggle posting ON for ig_main (currently connected, active=true, posting=false) -> confirmation dialog -> account-set.
    const igRow = rowOf(biz.accounts.ig_main)
    const igSwitch = within(igRow).getByRole('switch')
    expect(igSwitch.getAttribute('aria-checked')).toBe('false')
    const prevSet = bridge.of('account-set').length
    await clickWhenEnabled(user, () => within(rowOf(biz.accounts.ig_main)).getByRole('switch'))
    const dlg = await waitFor(openDialog)
    await clickWhenEnabled(user, () => within(openDialog()).getByRole('button', { name: /turn posting on/i }))
    const setCall = await waitForNewCall(bridge, 'account-set', prevSet)
    expect(setCall.answer.ok).toBe(true)
    expect(setCall.args).toEqual(expect.arrayContaining(['--id', biz.accounts.ig_main, '--posting', 'true']))

    await waitForDialogClose(dlg)

    // New process confirms ig_main posting=true on disk.
    const afterPostOn = (await askBot(biz.homes, 'status')).json
    const igPersisted = (afterPostOn.accounts as Record<string, unknown>[]).find((a) => a.id === biz.accounts.ig_main)
    expect(igPersisted?.posting).toBe(true)
    await waitFor(() => {
      expect(within(rowOf(biz.accounts.ig_main)).getByRole('switch').getAttribute('aria-checked')).toBe('true')
    }, { timeout: 10_000 })

    // 2. Toggle posting OFF for ig_main -> account-set --posting false.
    const prevSetOff = bridge.of('account-set').length
    await clickWhenEnabled(user, () => within(rowOf(biz.accounts.ig_main)).getByRole('switch'))
    const setOffCall = await waitForNewCall(bridge, 'account-set', prevSetOff)
    expect(setOffCall.answer.ok).toBe(true)
    expect(setOffCall.args).toEqual(expect.arrayContaining(['--id', biz.accounts.ig_main, '--posting', 'false']))
    const afterPostOff = (await askBot(biz.homes, 'status')).json
    expect((afterPostOff.accounts as Record<string, unknown>[]).find((a) => a.id === biz.accounts.ig_main)?.posting).toBe(false)
    await waitFor(() => {
      expect(within(rowOf(biz.accounts.ig_main)).getByRole('switch').getAttribute('aria-checked')).toBe('false')
    }, { timeout: 10_000 })

    // 3. Resume a paused account (yt_paused: active=false -> active=true) via inline "Resume" button.
    const pausedRow = rowOf(biz.accounts.yt_paused)
    const prevResumePaused = bridge.of('account-set').length
    await clickWhenEnabled(user, () => within(rowOf(biz.accounts.yt_paused)).getByRole('button', { name: 'Resume' }))
    const resumePausedCall = await waitForNewCall(bridge, 'account-set', prevResumePaused)
    expect(resumePausedCall.answer.ok).toBe(true)
    expect(resumePausedCall.args).toEqual(expect.arrayContaining(['--id', biz.accounts.yt_paused, '--active', 'true']))
    const afterUnpause = (await askBot(biz.homes, 'status')).json
    expect((afterUnpause.accounts as Record<string, unknown>[]).find((a) => a.id === biz.accounts.yt_paused)?.active).toBe(true)
    await waitFor(() => {
      expect(within(rowOf(biz.accounts.yt_paused)).queryByRole('button', { name: 'Resume' })).toBeNull()
    }, { timeout: 10_000 })

    // 4. Pause an active account (yt_main) via row More menu -> Pause.
    const prevPauseAcct = bridge.of('account-set').length
    await chooseRowMenu(user, () => rowOf(biz.accounts.yt_main), 'Pause')
    const pauseAcctCall = await waitForNewCall(bridge, 'account-set', prevPauseAcct)
    expect(pauseAcctCall.answer.ok).toBe(true)
    expect(pauseAcctCall.args).toEqual(expect.arrayContaining(['--id', biz.accounts.yt_main, '--active', 'false']))
    const afterPauseYt = (await askBot(biz.homes, 'status')).json
    expect((afterPauseYt.accounts as Record<string, unknown>[]).find((a) => a.id === biz.accounts.yt_main)?.active).toBe(false)
    await waitFor(() => {
      expect(rowOf(biz.accounts.yt_main).textContent).toContain('Paused')
    }, { timeout: 10_000 })

    // Resume yt_main back so it stays connected for later actions.
    const prevReEnableYt = bridge.of('account-set').length
    await clickWhenEnabled(user, () => within(rowOf(biz.accounts.yt_main)).getByRole('button', { name: 'Resume' }))
    await waitForNewCall(bridge, 'account-set', prevReEnableYt)

    // 5. Clear block on blocked account (ig_blocked) via More menu -> "I cleared this" -> account-resume.
    const prevClearBlock = bridge.of('account-resume').length
    await chooseRowMenu(user, () => rowOf(biz.accounts.ig_blocked), 'I cleared this')
    const clearBlockCall = await waitForNewCall(bridge, 'account-resume', prevClearBlock)
    expect(clearBlockCall.answer.ok).toBe(true)
    expect(clearBlockCall.args).toEqual(['--id', biz.accounts.ig_blocked])
    const afterClear = (await askBot(biz.homes, 'status')).json
    const igBlkPersisted = (afterClear.accounts as Record<string, unknown>[]).find((a) => a.id === biz.accounts.ig_blocked)
    expect(igBlkPersisted?.state).not.toBe('blocked')
    await waitFor(() => {
      expect(rowOf(biz.accounts.ig_blocked).textContent).not.toContain('Blocked')
    }, { timeout: 10_000 })

    // 6. Sign-in again on tt_signin -> opens UX200 ConnectSetup dialog -> Open the tab sends validated connect_local (UX203, no real browser opened).
    const prevConnectLocal = bridge.other.filter((c) => c.cmd === 'connect_local').length
    await clickWhenEnabled(user, () => within(rowOf(biz.accounts.tt_signin)).getByRole('button', { name: /sign in again/i }))
    const ttCard = await screen.findByRole('article', { name: /TikTok.*tok\.pulse/i }, { timeout: 10_000 })
    expect(within(ttCard).getByLabelText('Username or email')).toBeTruthy()
    expect(within(ttCard).getByLabelText('Password')).toBeTruthy()
    // UX200: opening the sheet does not launch sign-in before the user picks a sign-in path.
    expect(bridge.other.filter((c) => c.cmd === 'connect_local')).toHaveLength(prevConnectLocal)
    await clickWhenEnabled(user, () => within(ttCard).getByRole('button', { name: 'Open the tab', exact: true }))
    await waitFor(() => {
      expect(bridge.other.filter((c) => c.cmd === 'connect_local').length).toBeGreaterThan(prevConnectLocal)
    })
    const localCall = bridge.other.filter((c) => c.cmd === 'connect_local').at(-1)!
    const req = (localCall.args as { request: Record<string, unknown> }).request
    expect(req).toEqual(expect.objectContaining({
      kind: 'sign_in',
      target: 'tiktok',
      accountId: biz.accounts.tt_signin,
      manual: true,
    }))
    expect(req.login).toBeUndefined()
    expect(req.password).toBeUndefined()
    expect(String(req.session)).toMatch(/^[0-9a-f-]{36}$/i)
    // Close sign-in dialog cleanly
    const signinDlg = screen.queryByRole('dialog')
    if (signinDlg) {
      const cancelBtn = within(signinDlg).queryAllByRole('button', { name: /cancel|close/i })[0]
      if (cancelBtn) await clickWhenEnabled(user, cancelBtn)
      await settle(60)
    }

    // 7. Start posting bot -> confirmation dialog -> checked up to validated bot-start call.
    const prevStart = bridge.of('bot-start').length
    const startBtn = screen.getAllByRole('button', { name: /start posting bot/i })[0]
    await clickWhenEnabled(user, () => screen.getAllByRole('button', { name: /start posting bot/i })[0])
    await settle(60)
    const startDlg = screen.queryByRole('dialog')
    if (startDlg) {
      await clickWhenEnabled(user, () => within(openDialog()).getByRole('button', { name: /turn posting on & start/i }))
    }
    const startCall = await waitForNewCall(bridge, 'bot-start', prevStart)
    expect(startCall.intercepted).toBe(true)
    expect(startCall.answer.ok).toBe(true)
    expect(startCall.args).toEqual([])
    if (startDlg) await waitForDialogClose(startDlg)
    await bridge.waitForIdle()

    // 8. Disconnect an account (yt_paused) via More menu -> Disconnect -> confirm -> account-remove.
    const prevRemove = bridge.of('account-remove').length
    await chooseRowMenu(user, () => rowOf(biz.accounts.yt_paused), 'Disconnect')
    const discDlg = openDialog()
    await clickWhenEnabled(user, () => within(openDialog()).getByRole('button', { name: /^disconnect$/i }))
    const removeCall = await waitForNewCall(bridge, 'account-remove', prevRemove)
    expect(removeCall.answer.ok).toBe(true)
    expect(removeCall.args).toEqual(expect.arrayContaining(['--id', biz.accounts.yt_paused]))
    await waitForDialogClose(discDlg)
    const afterRemove = (await askBot(biz.homes, 'status')).json
    expect((afterRemove.accounts as Record<string, unknown>[]).some((a) => a.id === biz.accounts.yt_paused)).toBe(false)
    await waitFor(() => {
      expect(document.querySelector(`[data-account-id="${biz.accounts.yt_paused}"]`)).toBeNull()
    }, { timeout: 10_000 })
  }, 180_000)

  it('Campaigns: walks profit strategy, profit toggle, manual join (campaign-joined), skip, and work with fresh-process checks', async () => {
    const { bridge, user } = await openRealApp({ homes: biz.homes })
    await goToTab(user, 'Campaigns')

    // Wait for initial profit-get and campaigns list to render.
    await waitFor(() => {
      expect(bridge.of('profit-get').length).toBeGreaterThanOrEqual(1)
      expect(screen.getAllByText('Creator Podcast Season 4').length).toBeGreaterThanOrEqual(1)
      expect(screen.getAllByText('Morning Tech Show').length).toBeGreaterThanOrEqual(1)
      expect(screen.getAllByText('Finance Weekly Clips').length).toBeGreaterThanOrEqual(1)
    }, { timeout: 15_000 })

    // 1. Switch profit strategy from max -> steady.
    const prevProfSet = bridge.of('profit-set').length
    await clickWhenEnabled(user, () => screen.getByRole('button', { name: /steady/i }))
    const profCall = await waitForNewCall(bridge, 'profit-set', prevProfSet)
    expect(profCall.answer.ok).toBe(true)
    expect(profCall.args).toEqual(expect.arrayContaining(['--profile', 'steady', '--enabled', 'true']))
    const afterSteady = (await askBot(biz.homes, 'profit-get')).json
    expect(afterSteady.profile).toBe('steady')
    expect(afterSteady.enabled).toBe(true)
    await waitFor(() => {
      expect(screen.getByText(/Strategy set to Steady/i)).toBeTruthy()
    }, { timeout: 10_000 })

    // 2. Toggle profit ranking OFF -> profit-set --enabled false.
    const prevProfOff = bridge.of('profit-set').length
    const profitToggle = screen.getByRole('checkbox', { name: /profit ranking/i })
    await clickWhenEnabled(user, () => screen.getByRole('checkbox', { name: /profit ranking/i }))
    const profOffCall = await waitForNewCall(bridge, 'profit-set', prevProfOff)
    expect(profOffCall.answer.ok).toBe(true)
    expect(profOffCall.args).toEqual(expect.arrayContaining(['--enabled', 'false']))
    const afterProfOff = (await askBot(biz.homes, 'profit-get')).json
    expect(afterProfOff.enabled).toBe(false)
    await waitFor(() => {
      expect(screen.getByText(/Profit ranking turned off/i)).toBeTruthy()
    }, { timeout: 10_000 })

    // Turn profit ranking back ON.
    const prevProfOn = bridge.of('profit-set').length
    await clickWhenEnabled(user, () => screen.getByRole('checkbox', { name: /profit ranking/i }))
    await waitForNewCall(bridge, 'profit-set', prevProfOn)

    // 3. Mark manual-join Clipster campaign as joined ("I joined this" -> campaign-joined).
    const prevJoined = bridge.of('campaign-joined').length
    const clipsterActs = screen.getByRole('group', { name: 'Actions for Morning Tech Show' })
    await clickWhenEnabled(user, () => within(screen.getByRole('group', { name: 'Actions for Morning Tech Show' })).getByRole('button', { name: /i joined this/i }))
    const joinedCall = await waitForNewCall(bridge, 'campaign-joined', prevJoined)
    expect(joinedCall.answer.ok).toBe(true)
    const afterJoin = (await askBot(biz.homes, 'status')).json
    const deskAfterJoin = afterJoin.desk as Record<string, unknown>
    const clipsterAfter = (deskAfterJoin.campaigns as Record<string, unknown>[]).find(
      (c) => c.id === biz.campaigns.open_clipster || c.key === biz.campaigns.open_clipster_key
    )
    expect(clipsterAfter?.status).toBe('joined')
    await waitFor(() => {
      expect(screen.getByText(/Marked joined: Morning Tech Show/i)).toBeTruthy()
    }, { timeout: 10_000 })

    // 4. Skip an open campaign (Finance Weekly Clips -> campaign-set --action skip).
    const prevSkip = bridge.of('campaign-set').length
    const vyroActs = screen.getByRole('group', { name: 'Actions for Finance Weekly Clips' })
    await clickWhenEnabled(user, () => within(screen.getByRole('group', { name: 'Actions for Finance Weekly Clips' })).getByRole('button', { name: /^skip$/i }))
    const skipCall = await waitForNewCall(bridge, 'campaign-set', prevSkip)
    expect(skipCall.answer.ok).toBe(true)
    expect(skipCall.args).toEqual(expect.arrayContaining(['--action', 'skip']))
    const afterSkip = (await askBot(biz.homes, 'status')).json
    const vyroAfterSkip = ((afterSkip.desk as Record<string, unknown>).campaigns as Record<string, unknown>[]).find(
      (c) => c.id === biz.campaigns.open_vyro || c.key === biz.campaigns.open_vyro_key
    )
    expect(String(vyroAfterSkip?.blocked ?? '')).toContain('skipped')
    await waitFor(() => {
      expect(screen.getByText(/Skipped Finance Weekly Clips/i)).toBeTruthy()
    }, { timeout: 10_000 })

    // 5. Switch to Skipped filter and click "Work on" -> campaign-set --action work.
    await clickWhenEnabled(user, () => screen.getByRole('button', { name: /^skipped(?:\s+\d+)?$/i }))
    const workBtn = await waitFor(() => {
      const grp = screen.getByRole('group', { name: 'Actions for Finance Weekly Clips' })
      return within(grp).getByRole('button', { name: /^work on$/i })
    }, { timeout: 15_000 })
    const prevWork = bridge.of('campaign-set').length
    await clickWhenEnabled(user, () => within(screen.getByRole('group', { name: 'Actions for Finance Weekly Clips' })).getByRole('button', { name: /^work on$/i }))
    const workCall = await waitForNewCall(bridge, 'campaign-set', prevWork)
    expect(workCall.answer.ok).toBe(true)
    expect(workCall.args).toEqual(expect.arrayContaining(['--action', 'work']))
    const afterWork = (await askBot(biz.homes, 'status')).json
    const vyroAfterWork = ((afterWork.desk as Record<string, unknown>).campaigns as Record<string, unknown>[]).find(
      (c) => c.id === biz.campaigns.open_vyro || c.key === biz.campaigns.open_vyro_key
    )
    // UX53: the unread Vyro brief hold remains on the bot status, while the user skip is cleared.
    expect(String(vyroAfterWork?.blocked ?? '')).not.toMatch(/skipped/i)
    await screen.findByText(/Working on Finance Weekly Clips/i)
    // And the Vyro row is open again in the UI (shows "I joined this" and "Skip", not "Work on").
    await clickWhenEnabled(user, () => screen.getByRole('button', { name: /^not joined(?:\s+\d+)?$/i }))
    const openGrp = await waitFor(() => {
      const grp = screen.getByRole('group', { name: 'Actions for Finance Weekly Clips' })
      expect(within(grp).getByRole('button', { name: /i joined this/i })).toBeTruthy()
      expect(within(grp).getByRole('button', { name: /^skip$/i })).toBeTruthy()
      expect(within(grp).queryByRole('button', { name: /^work on$/i })).toBeNull()
      return grp
    }, { timeout: 15_000 })
    expect(openGrp).toBeTruthy()
    await bridge.waitForIdle()
  }, 60_000)

  it('Home top bar: Pause, Resume, and Stop bot persist paused_by_hand in a new bot process', async () => {
    // Use real bot CLI for every verb; only mirror running=true in the UI status projection
    // so the Pause/Resume/Stop buttons render without spawning a lingering daemon.
    let fakeRunning = true
    const { bridge, user } = await openRealApp({
      homes: biz.homes,
      transformBotAnswer: (verb, ans) => {
        if (verb === 'bot-stop' && ans.ok) fakeRunning = false
        if (verb === 'status' && ans.ok && ans.bot && typeof ans.bot === 'object') {
          return { ...ans, bot: { ...(ans.bot as Record<string, unknown>), running: fakeRunning } }
        }
        return ans
      }
    })
    await goToTab(user, 'Home')
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /^pause$/i })).toBeTruthy()
    }, { timeout: 15_000 })

    // 1. Click Pause -> real bot-pause -> new process verifies paused_by_hand=true -> UI shows Resume.
    const prevPause = bridge.of('bot-pause').length
    await clickWhenEnabled(user, () => screen.getByRole('button', { name: /^pause$/i }))
    const pauseCall = await waitForNewCall(bridge, 'bot-pause', prevPause)
    expect(pauseCall.answer.ok).toBe(true)
    expect((await askBot(biz.homes, 'status')).json.paused_by_hand).toBe(true)
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /^resume$/i })).toBeTruthy()
    }, { timeout: 10_000 })

    // 2. Click Resume -> real bot-resume -> new process verifies paused_by_hand=false -> UI shows Pause.
    const prevResume = bridge.of('bot-resume').length
    await clickWhenEnabled(user, () => screen.getByRole('button', { name: /^resume$/i }))
    const resumeCall = await waitForNewCall(bridge, 'bot-resume', prevResume)
    expect(resumeCall.answer.ok).toBe(true)
    expect((await askBot(biz.homes, 'status')).json.paused_by_hand).toBe(false)
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /^pause$/i })).toBeTruthy()
    }, { timeout: 10_000 })

    // 3. Click Stop -> real bot-stop accepted -> UI shows Stopped / Start posting bot.
    const prevStop = bridge.of('bot-stop').length
    await clickWhenEnabled(user, () => screen.getByRole('button', { name: /^stop$/i }))
    const stopCall = await waitForNewCall(bridge, 'bot-stop', prevStop)
    expect(stopCall.answer.ok).toBe(true)
    await waitFor(() => {
      expect(screen.getAllByRole('button', { name: /start posting bot/i }).length).toBeGreaterThanOrEqual(1)
    }, { timeout: 10_000 })
    await bridge.waitForIdle()
  }, 60_000)
})
