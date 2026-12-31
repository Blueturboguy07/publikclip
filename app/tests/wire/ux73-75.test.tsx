// @vitest-environment jsdom
/**
 * Real-screen wire tests for UX73, UX74, and UX75 written from docs/INVARIANTS.md:
 *   - UX73: copied agent prompt holds cli path, stage, first commands[].cmd, and `autoclip app next`,
 *           never `[object Object]`; on no answer from the bot, reason is shown and nothing is copied.
 *   - UX74: confirming `Turn posting on` leaves posting on for account x of the list iff x is ticked,
 *           changes no account outside the list (tested with 1, 2, and 3 accounts); a refresh while
 *           open never changes a tick; a refused change stops the rest and stays on screen.
 *   - UX75: `account-signin-pick` with `--session`, valid `--channel-id`, and optional `--handle` is
 *           accepted without `--platform`; every other verb still refuses non-YouTube `--channel-id`.
 */
import { execFileSync } from 'node:child_process'
import { mkdirSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { act, screen, waitFor, within } from '@testing-library/react'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'
import {
  askBot,
  assertRealHomeUntouched,
  createTempBotHomes,
  desktopCheckBotCall,
  parseBotRsAllowList,
  resolveBotDir,
  resolveBotPython,
  snapshotRealHome,
  type RealHomeSnapshot,
  type TempBotHomes
} from './desktop-bridge'
import {
  clickWhenEnabled,
  closeRealApp,
  goToTab,
  openDialog,
  openRealApp,
  rowOf,
  waitForDialogClose,
  waitForNewCall
} from './ui-kit'

interface MiniSeedAccount {
  id: string
  platform: 'youtube' | 'instagram' | 'tiktok'
  handle: string
  active: boolean
  posting: boolean
  state: 'connected' | 'sign_in_again'
}

function seedAccounts(
  specs: Array<{
    platform: 'youtube' | 'instagram' | 'tiktok'
    handle: string
    active: boolean
    posting: boolean
    state: 'connected' | 'sign_in_again'
    channelId?: string
  }>
): { homes: TempBotHomes; accounts: MiniSeedAccount[] } {
  const homes = createTempBotHomes('ux74')
  const botDir = resolveBotDir()
  const py = resolveBotPython(botDir)
  const script = `
import json, os, sys
from datetime import datetime, timezone
from pathlib import Path
from autoclip import appbridge, db
from autoclip.config import load

specs = json.loads(sys.argv[1])
home = Path(os.environ["AUTOCLIP_HOME"])
now = datetime.now(timezone.utc).isoformat(timespec="seconds")
created = []
for s in specs:
    args = ["account-add", "--platform", s["platform"], "--handle", s["handle"]]
    if s.get("channelId"):
        args += ["--channel-id", s["channelId"]]
    res = appbridge.dispatch(load(home), args)
    assert res.get("ok"), res
    aid = res["account"]["id"]
    res2 = appbridge.dispatch(load(home), [
        "account-set", "--id", aid,
        "--active", "true" if s["active"] else "false",
        "--posting", "true" if s["posting"] else "false",
    ])
    assert res2.get("ok"), res2
    created.append({
        "id": aid,
        "platform": s["platform"],
        "handle": s["handle"],
        "active": s["active"],
        "posting": s["posting"],
        "state": s["state"],
    })

cfg = load(home)
for item in created:
    acct = cfg.account(item["id"])
    if acct and acct.profile_dir:
        d = home / str(acct.profile_dir) / "Default"
        d.mkdir(parents=True, exist_ok=True)
        (d / "Preferences").write_text("{}", encoding="utf-8")

conn = db.connect(cfg)
try:
    for item in created:
        db.kv_set(conn, f"{db.ACCOUNT_CHECK_PREFIX}{item['id']}", json.dumps({
            "state": item["state"],
            "handle_seen": item["handle"] if item["state"] == "connected" else None,
            "why": None if item["state"] == "connected" else "Session expired",
            "checked_at": now,
        }))
    conn.commit()
finally:
    conn.close()

print(json.dumps(created))
`
  const stdout = execFileSync(py, ['-c', script, JSON.stringify(specs)], {
    env: {
      ...process.env,
      PYTHONPATH: path.join(botDir, 'src'),
      PYTHONDONTWRITEBYTECODE: '1',
      PYTHONUTF8: '1',
      AUTOCLIP_HOME: homes.autoclipHome,
      PUBLIKCLIP_HOME: homes.publikclipHome,
      HOME: homes.fakeUserHome,
      AUTOCLIP_NO_SYNC: '1',
      TZ: 'UTC'
    },
    encoding: 'utf8',
    timeout: 30_000
  })
  const accounts = JSON.parse(stdout.trim()) as MiniSeedAccount[]
  return { homes, accounts }
}

function accountById(statusJson: Record<string, unknown>, id: string): Record<string, unknown> {
  const list = (statusJson.accounts as Array<Record<string, unknown>>) ?? []
  const found = list.find((a) => a.id === id)
  if (!found) throw new Error(`Account ${id} not found in status`)
  return found
}

describe('UX73, UX74, UX75 real-screen wire tests', () => {
  let beforeSnap: RealHomeSnapshot
  const tempHomes: TempBotHomes[] = []

  beforeAll(() => {
    beforeSnap = snapshotRealHome()
  })

  afterEach(async () => {
    await closeRealApp()
    vi.restoreAllMocks()
  })

  afterAll(() => {
    for (const h of tempHomes) h.cleanup()
    assertRealHomeUntouched(beforeSnap)
  })

  it('UX73: copied agent prompt holds cli path, stage, first commands[].cmd, and autoclip app next without [object Object]', async () => {
    const homes = createTempBotHomes('ux73-ok')
    tempHomes.push(homes)
    const realNext = (await askBot(homes, 'next')).json
    expect(realNext.ok).toBe(true)
    const firstCmd = ((realNext.commands as Array<{ cmd: string }>) ?? [])[0]?.cmd
    expect(typeof firstCmd).toBe('string')
    expect(firstCmd.length).toBeGreaterThan(0)

    const launcherDir = path.join(homes.root, "My Bot's 100% Dir")
    mkdirSync(launcherDir, { recursive: true })
    const cliPath = path.join(launcherDir, 'autoclip.sh')
    writeFileSync(cliPath, '#!/bin/sh\necho ok\n', { mode: 0o755 })

    const { bridge, user } = await openRealApp({
      homes,
      extraCommands: {
        get_setup_state: () => ({ has_gemini_key: true, onboarded: false, engine: 'publik' })
      },
      transformBotAnswer: (verb, ans) => (verb === 'next' && ans.ok ? { ...ans, cli: cliPath } : ans)
    })
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true
    })

    const openAgentBtn = await waitFor(
      () => screen.getByRole('button', { name: /set up with your own agent/i }),
      { timeout: 15_000 }
    )
    await clickWhenEnabled(user, openAgentBtn)

    const copyBtn = await waitFor(
      () => screen.getByRole('button', { name: /copy agent prompt/i }),
      { timeout: 15_000 }
    )
    await waitFor(() => {
      expect((copyBtn as HTMLButtonElement).disabled).toBe(false)
    }, { timeout: 10_000 })

    await clickWhenEnabled(user, copyBtn)
    await waitFor(() => {
      expect(writeText).toHaveBeenCalledTimes(1)
    }, { timeout: 10_000 })

    const copied = String(writeText.mock.calls[0]?.[0] ?? '')
    const quotedCli = `"${cliPath}"`
    const expectedFirstCmd = firstCmd.replace(/^autoclip(?=\s|$)/, () => quotedCli)
    expect(copied).toContain(quotedCli)
    expect(copied).toContain(expectedFirstCmd)
    expect(copied).toContain(`${quotedCli} app next`)
    // UX87: every command line starts with the quoted path of the shipped command, never bare `autoclip `.
    for (const line of copied.split('\n')) {
      const cmdMatch = line.match(/^(?:Start with|After each step run):\s*(.+)$/)
      if (cmdMatch) {
        expect(cmdMatch[1].startsWith(`${quotedCli} `)).toBe(true)
      }
      expect(line.trimStart().startsWith('autoclip ')).toBe(false)
    }
    const stageText =
      typeof realNext.stage === 'string' && realNext.stage.trim()
        ? realNext.stage.trim()
        : 'ready'
    expect(copied.toLowerCase()).toContain(stageText.toLowerCase())
    expect(copied).not.toContain('[object Object]')
    await screen.findByRole('button', { name: /^copied$/i })
    await bridge.waitForIdle()
  }, 45_000)

  it('UX73: when the bot gives no answer, the reason is shown on screen and nothing is copied', async () => {
    const homes = createTempBotHomes('ux73-no-answer')
    tempHomes.push(homes)

    const { bridge, user } = await openRealApp({
      homes,
      extraCommands: {
        get_setup_state: () => ({ has_gemini_key: true, onboarded: false, engine: 'publik' })
      },
      onBotApp: (verb) => {
        if (verb === 'next') {
          return { ok: false, code: 'bot_broken', error: 'The bot gave no answer.' }
        }
        return null
      }
    })
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true
    })

    const openAgentBtn = await waitFor(
      () => screen.getByRole('button', { name: /set up with your own agent/i }),
      { timeout: 15_000 }
    )
    await clickWhenEnabled(user, openAgentBtn)

    await waitFor(() => {
      expect(screen.getByText(/the bot gave no answer/i)).toBeTruthy()
    }, { timeout: 10_000 })

    const prevNext = bridge.of('next').length
    const copyBtn = screen.getByRole('button', { name: /copy agent prompt/i })
    await clickWhenEnabled(user, copyBtn)
    await waitForNewCall(bridge, 'next', prevNext)
    expect(await screen.findByText(/the bot gave no answer/i)).toBeTruthy()
    await bridge.waitForIdle()

    expect(writeText).not.toHaveBeenCalled()
  }, 45_000)

  it('UX74: Turn posting on dialog with 1 account leaves posting on iff ticked and leaves outside-list account unchanged', async () => {
    const { homes, accounts } = seedAccounts([
      { platform: 'youtube', handle: '@one.ready', active: true, posting: false, state: 'connected', channelId: 'UC1111111111111111111111' },
      { platform: 'instagram', handle: '@one.outside', active: true, posting: false, state: 'sign_in_again' }
    ])
    tempHomes.push(homes)
    const [a1, aOut] = accounts

    const { bridge, user } = await openRealApp({ homes })
    await goToTab(user, 'Home')

    // Click the Posting switch on a1 to open the Turn posting on dialog.
    const row1 = await waitFor(() => rowOf(a1.id), { timeout: 10_000 })
    await clickWhenEnabled(user, () => within(rowOf(a1.id)).getByRole('switch'))
    const dlg = await waitFor(() => openDialog(), { timeout: 10_000 })
    const boxes = within(dlg).getAllByRole('checkbox') as HTMLInputElement[]
    expect(boxes.length).toBe(1)
    expect(boxes[0].checked).toBe(true)

    const prevSet = bridge.of('account-set').length
    await clickWhenEnabled(user, () => within(openDialog()).getByRole('button', { name: /^turn posting on$/i }))
    await waitForNewCall(bridge, 'account-set', prevSet)
    await waitForDialogClose(dlg)
    await bridge.waitForIdle()

    const st = (await askBot(homes, 'status')).json
    expect(accountById(st, a1.id).posting).toBe(true)
    expect(accountById(st, aOut.id).posting).toBe(false)
  }, 45_000)

  it('UX74: Turn posting on dialog with 2 accounts leaves posting on iff ticked and leaves outside-list account unchanged', async () => {
    const { homes, accounts } = seedAccounts([
      { platform: 'youtube', handle: '@two.first', active: true, posting: false, state: 'connected', channelId: 'UC2222222222222222222222' },
      { platform: 'instagram', handle: '@two.second', active: true, posting: true, state: 'connected' },
      { platform: 'tiktok', handle: '@two.outside', active: true, posting: false, state: 'sign_in_again' }
    ])
    tempHomes.push(homes)
    const [a1, a2, aOut] = accounts

    const { bridge, user } = await openRealApp({ homes })
    await goToTab(user, 'Home')

    const row1 = await waitFor(() => rowOf(a1.id), { timeout: 10_000 })
    await clickWhenEnabled(user, () => within(rowOf(a1.id)).getByRole('switch'))
    const dlg = await waitFor(() => openDialog(), { timeout: 10_000 })
    const boxes = within(dlg).getAllByRole('checkbox') as HTMLInputElement[]
    expect(boxes.length).toBe(2)

    // Untick @two.second, keep @two.first ticked.
    const boxSecond = within(dlg).getByLabelText(/two\.second/i) as HTMLInputElement
    if (boxSecond.checked) await clickWhenEnabled(user, boxSecond)
    expect(boxSecond.checked).toBe(false)

    const prevSet = bridge.of('account-set').length
    await clickWhenEnabled(user, () => within(openDialog()).getByRole('button', { name: /^turn posting on$/i }))
    // applyPostingChoices runs account-set + refreshBotApp (status) sequentially per changed account (3 bot starts before the 2nd account-set lands).
    await waitFor(() => {
      expect(bridge.of('account-set').length).toBeGreaterThanOrEqual(prevSet + 2)
    }, { timeout: 45_000 })
    await waitForDialogClose(dlg)
    await bridge.waitForIdle()

    const st = (await askBot(homes, 'status')).json
    expect(accountById(st, a1.id).posting).toBe(true)
    expect(accountById(st, a2.id).posting).toBe(false)
    expect(accountById(st, aOut.id).posting).toBe(false)
  }, 90_000)

  it('UX74: Turn posting on dialog with 3 accounts turns unticked accounts off, ticked accounts on, preserves ticks across a live list refresh, and leaves outside-list accounts unchanged', async () => {
    const { homes, accounts } = seedAccounts([
      { platform: 'youtube', handle: '@three.one', active: true, posting: false, state: 'connected', channelId: 'UC3333333333333333333333' },
      { platform: 'instagram', handle: '@three.two', active: true, posting: true, state: 'connected' },
      { platform: 'tiktok', handle: '@three.three', active: true, posting: true, state: 'connected' },
      { platform: 'instagram', handle: '@three.outside', active: false, posting: false, state: 'connected' }
    ])
    tempHomes.push(homes)
    const [a1, a2, a3, aOut] = accounts

    const { bridge, user } = await openRealApp({ homes })
    await goToTab(user, 'Home')

    const row1 = await waitFor(() => rowOf(a1.id), { timeout: 10_000 })
    await clickWhenEnabled(user, () => within(rowOf(a1.id)).getByRole('switch'))
    const dlg = await waitFor(() => openDialog(), { timeout: 10_000 })
    const box1 = within(dlg).getByLabelText(/three\.one/i) as HTMLInputElement
    const box2 = within(dlg).getByLabelText(/three\.two/i) as HTMLInputElement
    const box3 = within(dlg).getByLabelText(/three\.three/i) as HTMLInputElement
    expect(within(dlg).getAllByRole('checkbox').length).toBe(3)

    // Choose [true, false, true]: a2 started with posting=true and is now unticked, so it MUST be turned OFF!
    if (!box1.checked) await clickWhenEnabled(user, box1)
    if (box2.checked) await clickWhenEnabled(user, box2)
    if (!box3.checked) await clickWhenEnabled(user, box3)
    expect([box1.checked, box2.checked, box3.checked]).toEqual([true, false, true])

    // Trigger a live account-list refresh while the dialog is open: ticks MUST NOT change.
    const prevStatus = bridge.of('status').length
    const { refreshBotApp } = await import('../../src/accounts/useBotApp')
    await act(() => refreshBotApp())
    await waitForNewCall(bridge, 'status', prevStatus)
    expect([box1.checked, box2.checked, box3.checked]).toEqual([true, false, true])

    // Confirm: a1 -> true, a2 -> false, a3 -> true, outside-list aOut stays true (unchanged).
    const prevSet = bridge.of('account-set').length
    await clickWhenEnabled(user, () => within(openDialog()).getByRole('button', { name: /^turn posting on$/i }))
    // Same sequential account-set + refreshBotApp loop across both changed accounts (a1 and a2).
    await waitFor(() => {
      expect(bridge.of('account-set').length).toBeGreaterThanOrEqual(prevSet + 2)
    }, { timeout: 45_000 })
    await waitForDialogClose(dlg)
    await bridge.waitForIdle()

    const st = (await askBot(homes, 'status')).json
    expect(accountById(st, a1.id).posting).toBe(true)
    expect(accountById(st, a2.id).posting).toBe(false)
    expect(accountById(st, a3.id).posting).toBe(true)
    expect(accountById(st, aOut.id).posting).toBe(false)
    expect(accountById(st, aOut.id).active).toBe(false)
  }, 120_000)

  it('UX74: a refused account-set change in Turn posting on stops the remaining changes and stays on screen', async () => {
    const { homes, accounts } = seedAccounts([
      { platform: 'youtube', handle: '@refuse.first', active: true, posting: false, state: 'connected', channelId: 'UC4444444444444444444444' },
      { platform: 'instagram', handle: '@refuse.second', active: true, posting: true, state: 'connected' },
      { platform: 'tiktok', handle: '@refuse.third', active: true, posting: true, state: 'connected' }
    ])
    tempHomes.push(homes)
    const [a1, a2, a3] = accounts

    const refusalMsg = 'Account locked by policy check.'
    const { bridge, user } = await openRealApp({
      homes,
      onBotApp: (verb) => {
        if (verb === 'account-set') {
          return { ok: false, code: 'refused', error: refusalMsg }
        }
        return null
      }
    })
    await goToTab(user, 'Home')

    const row1 = await waitFor(() => rowOf(a1.id), { timeout: 10_000 })
    await clickWhenEnabled(user, () => within(rowOf(a1.id)).getByRole('switch'))
    const dlg = await waitFor(() => openDialog(), { timeout: 10_000 })
    expect(within(dlg).getAllByRole('checkbox').length).toBe(3)

    // Untick @refuse.second and @refuse.third so all 3 accounts need an account-set change.
    await clickWhenEnabled(user, () => within(openDialog()).getByLabelText(/refuse\.second/i))
    await clickWhenEnabled(user, () => within(openDialog()).getByLabelText(/refuse\.third/i))

    const prevSet = bridge.of('account-set').length
    await clickWhenEnabled(user, () => within(openDialog()).getByRole('button', { name: /^turn posting on$/i }))

    await waitFor(() => {
      expect(screen.getByText(new RegExp(refusalMsg, 'i'))).toBeTruthy()
    }, { timeout: 10_000 })
    await bridge.waitForIdle()
    expect(openDialog()).toBe(dlg)
    expect((within(dlg).getByRole('button', { name: /^turn posting on$/i }) as HTMLButtonElement).disabled).toBe(false)

    // Stopped after the first refused account-set: never attempted the 2nd or 3rd account.
    expect(bridge.of('account-set').length).toBe(prevSet + 1)

    // Fresh process confirms none of the 3 accounts changed from their initial posting values.
    const st = (await askBot(homes, 'status')).json
    expect(accountById(st, a1.id).posting).toBe(false)
    expect(accountById(st, a2.id).posting).toBe(true)
    expect(accountById(st, a3.id).posting).toBe(true)
  }, 45_000)

  it('UX75: channel pick accepts --session, valid --channel-id, and optional --handle without --platform; non-YouTube verbs refuse --channel-id', () => {
    const rs = parseBotRsAllowList()

    const noHandle = desktopCheckBotCall(
      'account-signin-pick',
      ['--session', 'sess-ux75', '--channel-id', 'UC5555555555555555555555'],
      rs
    )
    expect(noHandle.ok).toBe(true)

    const withHandle = desktopCheckBotCall(
      'account-signin-pick',
      ['--session', 'sess-ux75', '--channel-id', 'UC5555555555555555555555', '--handle', '@studio.yt'],
      rs
    )
    expect(withHandle.ok).toBe(true)

    const badCid = desktopCheckBotCall(
      'account-signin-pick',
      ['--session', 'sess-ux75', '--channel-id', 'bad'],
      rs
    )
    expect(badCid.ok).toBe(false)

    const igAdd = desktopCheckBotCall(
      'account-add',
      ['--platform', 'instagram', '--handle', '@ig.user', '--channel-id', 'UC5555555555555555555555'],
      rs
    )
    expect(igAdd.ok).toBe(false)

    const ttAdd = desktopCheckBotCall(
      'account-add',
      ['--platform', 'tiktok', '--handle', '@tt.user', '--channel-id', 'UC5555555555555555555555'],
      rs
    )
    expect(ttAdd.ok).toBe(false)
  })
})
