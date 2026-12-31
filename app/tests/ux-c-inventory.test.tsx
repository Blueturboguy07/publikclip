// @vitest-environment jsdom
// Completeness guard for ux-c-* control tables across every Settings tab, ConnectDialog,
// PostingConfirmDialog, Account rows (and More menu + Disconnect dialog), and Onboarding.
// Fails immediately if any new interactive control appears on these surfaces without being added to the table.
// Also verifies that "Start bot" under Needs you asks the exact same confirmation question as TopBar "Start posting bot".
import { cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  collectControls,
  dialog,
  header,
  home,
  installStatefulUxBridge,
  open,
  press,
  rows,
  settle,
  text,
  topDialog,
  withAccounts
} from './ux-c-kit'

afterEach(cleanup)

// Canonical complete control table. Every interactive control in each surface MUST be listed here
// and covered by the ux-c-* persistence and isolation suites.
export const CONTROL_TABLE = {
  settingsAiAndKeys: [
    'button[button]:Publik API',
    'button[button]:Claude Code',
    'button[button]:Gemini key',
    'button[button]:Local Ollama',
    'button[button]:get key ↗',
    'input[password]:AIza…',
    'button[button]:SAVE KEY',
    'button[button]:get key ↗',
    'input[password]:Pexels API key',
    'button[button]:save',
    'button[button]:get key ↗',
    'input[password]:Freesound API key',
    'button[button]:save',
    'button[button]:get key ↗',
    'input[password]:Jamendo client id',
    'button[button]:save'
  ],
  settingsBotAndLimits: [
    'input[number]:Posting starts (hour)',
    'input[number]:Posting ends (hour)',
    'input[number]:Paid clips per day',
    'input[number]:Minimum gap (minutes)',
    'input[number]:Disk cap (GB)',
    'input[checkbox]:Hold new clips for review before posting',
    'button[button]:Save limits',
    'input[text]:Clip topics',
    'button[button]:Save topics',
    'button[button]:Fix 4 missing'
  ],
  settingsAppeals: [
    'button[button]:Ask before sending',
    'button[button]:Auto-send strong',
    'button[button]:Off',
    'textarea:How you edit (optional)',
    'button[button]:Save appeal settings'
  ],
  settingsDataAndUpdates: [
    'button[button]:Free up 500 MB',
    'button[button]:Recheck',
    'button[button]:Check for updates',
    'input[text]:Type DELETE to confirm',
    'button[button]:Delete everything'
  ],
  connectDialogInitial: [
    'button[button]:Close',
    'button[button]:YouTube',
    'button[button]:Instagram',
    'button[button]:TikTokbeta',
    'button[button]:No account yet?'
  ],
  connectDialogPostConnect: [
    'button[button]:Close',
    'button[button]:YouTube',
    'button[button]:Instagram',
    'button[button]:TikTokbeta',
    'button[button]:Turn posting on',
    'button[button]:Not this account? Switch',
    'button[button]:Connect another',
    'button[button]:Done'
  ],
  postingConfirmDialog: [
    'button[button]:Close',
    'input[checkbox]:YouTubezz_conn',
    'input[checkbox]:Instagram@zz_pausedpaused',
    'button[button]:Turn posting on & start',
    'button[button]:Cancel'
  ],
  accountRowConnected: [
    'button[button]{switch}:Posting for zz_conn',
    'button[button]:More actions for zz_conn'
  ],
  accountRowPaused: [
    'button[button]{switch}:Posting for @zz_paused',
    'button[button]:Resume',
    'button[button]:More actions for @zz_paused'
  ],
  accountRowSignInAgain: [
    'button[button]{switch}:Posting for @zz_reauth',
    'button[button]:Sign in again',
    'button[button]:More actions for @zz_reauth'
  ],
  accountRowBlocked: [
    'button[button]{switch}:Posting for zz_blocked',
    'button[button]:More actions for zz_blocked'
  ],
  accountRowWrongAccount: [
    'button[button]{switch}:Posting for @zz_wrong',
    'button[button]:Sign in again',
    'button[button]:More actions for @zz_wrong'
  ],
  accountRowNotConnected: [
    'button[button]{switch}:Posting for @zz_notconn',
    'button[button]:Connect',
    'button[button]:More actions for @zz_notconn'
  ],
  disconnectDialog: [
    'button[button]:Close',
    'input[checkbox]:Also delete saved browser session',
    'button[button]:Disconnect',
    'button[button]:Cancel'
  ],
  onboardingInitial: [
    'button[button]:Skip',
    'button[button]:Set up by chat',
    'button[button]:Pick video',
    'input[text]:Video link',
    'button[submit]:Clip',
    'input[file]:',
    'button[button]:YouTube',
    'button[button]:Instagram',
    'button[button]:TikTokbeta',
    'button[button]:No account yet?',
    'input[text]:Your website or @handle',
    'button[submit]:Read',
    'button[button]:Use my own AI',
    'button[button]:What is sent?',
    'button[button]:Set up with your own agent'
  ],
  onboardingOwnAiRadios: [
    'button[button]{radio}:Claude Code',
    'button[button]{radio}:Gemini key',
    'button[button]{radio}:Local Ollama'
  ]
} as const

describe('UX-C Completeness guard: fails if any unlisted control appears on any covered surface', () => {
  it('matches every interactive control across all 4 Settings tabs, ConnectDialog, PostingConfirmDialog, Account rows, and Disconnect dialog', async () => {
    const { user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts([
          { platform: 'youtube', handle: 'zz_conn', state: 'connected', posting: false },
          { platform: 'instagram', handle: 'zz_paused', state: 'paused', posting: true },
          { platform: 'tiktok', handle: 'zz_reauth', state: 'sign_in_again', posting: false },
          { platform: 'youtube', handle: 'zz_blocked', state: 'blocked', state_why: 'Captcha', posting: false },
          { platform: 'instagram', handle: 'zz_wrong', state: 'wrong_account', posting: false },
          { platform: 'tiktok', handle: 'zz_notconn', state: 'not_connected', posting: false }
        ])(f)
        installStatefulUxBridge(f)
      }
    )

    const allRows = rows()
    expect(allRows).toHaveLength(6)
    expect(collectControls(allRows[0])).toEqual([...CONTROL_TABLE.accountRowConnected])
    expect(collectControls(allRows[1])).toEqual([...CONTROL_TABLE.accountRowPaused])
    expect(collectControls(allRows[2])).toEqual([...CONTROL_TABLE.accountRowSignInAgain])
    expect(collectControls(allRows[3])).toEqual([...CONTROL_TABLE.accountRowBlocked])
    expect(collectControls(allRows[4])).toEqual([...CONTROL_TABLE.accountRowWrongAccount])
    expect(collectControls(allRows[5])).toEqual([...CONTROL_TABLE.accountRowNotConnected])

    // Disconnect dialog controls (via More actions -> Disconnect)
    await user.click(within(allRows[0]).getByRole('button', { name: /more actions for zz_conn/i }))
    await settle()
    await user.click(screen.getByRole('menuitem', { name: /^disconnect$/i }))
    await settle()
    expect(collectControls(topDialog()!)).toEqual([...CONTROL_TABLE.disconnectDialog])
    await user.keyboard('{Escape}')
    await settle()

    // All 4 Settings tabs
    await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
    await settle()
    const d = dialog()!

    const tabSpecs: Array<[string, readonly string[]]> = [
      ['AI and keys', CONTROL_TABLE.settingsAiAndKeys],
      ['Bot and limits', CONTROL_TABLE.settingsBotAndLimits],
      ['Appeals', CONTROL_TABLE.settingsAppeals],
      ['Data and updates', CONTROL_TABLE.settingsDataAndUpdates]
    ]
    for (const [tabName, expected] of tabSpecs) {
      await user.click(within(d).getByRole('tab', { name: new RegExp(tabName, 'i') }))
      await settle()
      const panel = d.querySelector('[role="tabpanel"]') ?? d
      expect(collectControls(panel), `Unexpected or missing control in Settings -> ${tabName}`).toEqual([...expected])
    }
    await user.keyboard('{Escape}')
    await settle()

    // ConnectDialog (initial and post-connect)
    await user.click(screen.getByRole('button', { name: /connect account/i }))
    await settle()
    expect(collectControls(topDialog()!)).toEqual([...CONTROL_TABLE.connectDialogInitial])
    await user.click(within(topDialog()!).getByRole('button', { name: /instagram/i }))
    await waitFor(() => {
      expect(text(topDialog())).toMatch(/connected/i)
    }, { timeout: 3000 })
    expect(collectControls(topDialog()!)).toEqual([...CONTROL_TABLE.connectDialogPostConnect])
    await user.click(within(topDialog()!).getByRole('button', { name: /^done$/i }))
    await settle()

    // PostingConfirmDialog
    cleanup()
    const view2 = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts([
          { platform: 'youtube', handle: 'zz_conn', state: 'connected', posting: false },
          { platform: 'instagram', handle: 'zz_paused', state: 'paused', posting: false }
        ])(f)
        installStatefulUxBridge(f)
      }
    )
    await view2.user.click(within(header()!).getByRole('button', { name: 'Start posting bot' }))
    await settle()
    const mixedDlg = topDialog()!
    expect(collectControls(mixedDlg)).toEqual([...CONTROL_TABLE.postingConfirmDialog])
    // UX90: running account starts ticked, paused account starts unticked when not all are paused
    const mixedBoxes = within(mixedDlg).getAllByRole('checkbox') as HTMLInputElement[]
    expect(mixedBoxes.map(b => b.checked)).toEqual([true, false])

    // UX90: when every listed account is paused, all start ticked and show the paused label
    cleanup()
    const view3 = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts([
          { platform: 'youtube', handle: 'zz_paused_yt', state: 'paused', posting: false },
          { platform: 'instagram', handle: 'zz_paused_ig', state: 'paused', posting: false }
        ])(f)
        installStatefulUxBridge(f)
      }
    )
    await view3.user.click(within(header()!).getByRole('button', { name: 'Start posting bot' }))
    await settle()
    const allPausedDlg = topDialog()!
    expect(collectControls(allPausedDlg)).toEqual([
      'button[button]:Close',
      'input[checkbox]:YouTubezz_paused_ytpaused',
      'input[checkbox]:Instagram@zz_paused_igpaused',
      'button[button]:Turn posting on & start',
      'button[button]:Cancel'
    ])
    const allPausedBoxes = within(allPausedDlg).getAllByRole('checkbox') as HTMLInputElement[]
    expect(allPausedBoxes.map(b => b.checked)).toEqual([true, true])
  })

  it('matches every interactive control on Onboarding (initial and with Use my own AI expanded)', async () => {
    const { user } = await open(
      { accounts: [], desk: null, remote: null, setup: { has_gemini_key: true, onboarded: false } },
      f => installStatefulUxBridge(f)
    )

    expect(collectControls(document.body)).toEqual([...CONTROL_TABLE.onboardingInitial])

    await user.click(screen.getByRole('button', { name: /use my own ai/i }))
    await settle()
    expect(collectControls(document.body)).toEqual([
      ...CONTROL_TABLE.onboardingInitial,
      ...CONTROL_TABLE.onboardingOwnAiRadios
    ])
  })
})

describe('Needs you "Start bot" asks the same confirmation question as top "Start posting bot"', () => {
  it('opens the exact same PostingConfirmDialog pre-ticked with ready accounts and calls account-set + bot-start only after confirmation', async () => {
    const { fake, user } = await home(
      {
        bot: { installed: true, running: false, pid: null, posting_on: false, paused_by_hand: false },
        desk: {
          time: new Date().toISOString(),
          loop: { alive: false },
          paused: false,
          blocks: [],
          muted: [],
          posts: [],
          recent_posts: [],
          post_plan: [],
          accounts: []
        }
      },
      f => {
        withAccounts([
          { platform: 'youtube', handle: 'zz_needs_start_yt', state: 'connected', posting: false },
          { platform: 'instagram', handle: 'zz_needs_start_ig', state: 'connected', posting: false }
        ])(f)
        installStatefulUxBridge(f)
      }
    )

    const main = document.querySelector('main')!
    const needsHeading = within(main).getByRole('heading', { name: /needs you/i })
    const needsList = needsHeading.parentElement?.querySelector('ul') ?? main
    await user.click(within(needsList).getByRole('button', { name: /start bot/i }))
    await settle()

    expect(fake.of('bot-start')).toHaveLength(0)
    const d = topDialog()
    expect(d).toBeTruthy()
    expect(text(d)).toContain('zz_needs_start_yt')
    expect(text(d)).toContain('@zz_needs_start_ig')
    const boxes = within(d!).getAllByRole('checkbox') as HTMLInputElement[]
    expect(boxes).toHaveLength(2)
    expect(boxes.every(b => b.checked)).toBe(true)

    await press(user, /cancel/i, d!)
    expect(fake.of('bot-start')).toHaveLength(0)
    expect(fake.of('account-set')).toHaveLength(0)

    await user.click(within(needsList).getByRole('button', { name: /start bot/i }))
    await settle()
    await press(user, /turn posting on & start/i, topDialog()!)
    expect(fake.of('account-set').filter((c: any) => fake.flags(c.args).posting === 'true')).toHaveLength(2)
    expect(fake.of('bot-start')).toHaveLength(1)
  })
})
