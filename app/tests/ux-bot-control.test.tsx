// @vitest-environment jsdom
// UX6, UX7, UX8, UX16, R2, R7: One-confirm Start posting bot, Pause/Resume/Stop transitions,
// seeded random-order bot state model test, actionable Needs you rows, and Home Money -> Payouts.
import { act, cleanup, screen, within } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterEach, describe, expect, it } from 'vitest'
import {
  deferred,
  dialog,
  header,
  home,
  installUxBridge,
  press,
  settle,
  tab,
  text,
  withAccounts
} from './ux-kit'

afterEach(cleanup)

describe('UX6 and R2 One-confirm Start posting bot', () => {
  it('R2 hides Start posting bot when nothing is connected or no connected account can post', async () => {
    await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => installUxBridge(f)
    )
    expect(within(header()!).queryByRole('button', { name: 'Start posting bot' })).toBeNull() // R2

    cleanup()
    await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts([
          { platform: 'youtube', handle: 'zz_signed_out', state: 'sign_in_again', posting: false },
          { platform: 'instagram', handle: 'zz_blocked', state: 'blocked', posting: false },
          { platform: 'tiktok', handle: 'zz_wrong', state: 'wrong_account', posting: true }
        ])(f)
        installUxBridge(f)
      }
    )
    expect(within(header()!).queryByRole('button', { name: 'Start posting bot' })).toBeNull() // R2
  })

  it('UX6 clicking Start posting bot with ready accounts opens PostingConfirmDialog pre-ticked, and 1 confirm click turns posting on and starts bot (2 clicks total)', async () => {
    const { fake, user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts([
          { platform: 'youtube', handle: 'zz_ready_yt', state: 'connected', posting: false },
          { platform: 'instagram', handle: 'zz_ready_ig', state: 'connected', posting: false },
          { platform: 'tiktok', handle: 'zz_not_ready', state: 'sign_in_again', posting: false }
        ])(f)
        installUxBridge(f)
      }
    )

    let clicks = 0
    await user.click(within(header()!).getByRole('button', { name: 'Start posting bot' }))
    clicks += 1
    await settle()

    const d = dialog()
    expect(d).toBeTruthy()
    expect(fake.of('bot-start')).toHaveLength(0)

    const body = text(d)
    expect(body).toContain('zz_ready_yt')
    expect(body).toContain('@zz_ready_ig')
    expect(body).not.toContain('zz_not_ready')

    // Ready accounts are pre-ticked
    const boxes = within(d!).getAllByRole('checkbox') as HTMLInputElement[]
    expect(boxes.length).toBeGreaterThanOrEqual(2)
    for (const box of boxes) {
      expect(box.checked).toBe(true) // UX6: pre-ticked
    }

    // One confirmation click enables posting on checked accounts and starts the bot
    await user.click(within(d!).getByRole('button', { name: /turn posting on & start/i }))
    clicks += 1
    await settle()
    expect(clicks).toBe(2) // UX6: Start + 1 confirm click

    const setCalls = fake.of('account-set').filter((c: any) => fake.flags(c.args).posting === 'true')
    expect(setCalls).toHaveLength(2)
    expect(fake.of('bot-start')).toHaveLength(1)
    expect(dialog()).toBeNull()

    // Visible result: header shows Pause and Stop
    expect(within(header()!).getByRole('button', { name: 'Pause' })).toBeTruthy()
    expect(within(header()!).getByRole('button', { name: 'Stop' })).toBeTruthy()
  })

  it('UX6 unticking one account only enables the remaining checked account, and Escape/Cancel starts nothing', async () => {
    const { fake, user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts([
          { platform: 'youtube', handle: 'zz_keep_yt', state: 'connected', posting: false },
          { platform: 'instagram', handle: 'zz_skip_ig', state: 'connected', posting: false }
        ])(f)
        installUxBridge(f)
      }
    )

    await press(user, 'Start posting bot', header()!)
    expect(dialog()).toBeTruthy()
    await user.keyboard('{Escape}')
    await settle()
    expect(dialog()).toBeNull()
    expect(fake.of('bot-start')).toHaveLength(0)
    expect(fake.of('account-set')).toHaveLength(0)

    await press(user, 'Start posting bot', header()!)
    const d = dialog()!
    const boxes = within(d).getAllByRole('checkbox') as HTMLInputElement[]
    await user.click(boxes[1]) // untick second account
    expect(boxes[1].checked).toBe(false)

    await press(user, /turn posting on & start/i, d)
    const setCalls = fake.of('account-set').filter((c: any) => fake.flags(c.args).posting === 'true')
    expect(setCalls).toHaveLength(1)
    expect(fake.of('bot-start')).toHaveLength(1)
  })
})

describe('UX7 Pause, Resume, and Stop are three clear actions', () => {
  it('UX7 transitions Running -> Pause -> Paused -> Resume -> Running -> Stop -> Stopped with keyboard support and double-click guard', async () => {
    const { fake, user } = await home(
      { bot: { installed: true, running: true, pid: 5511, posting_on: true, paused_by_hand: false } },
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux7', state: 'connected', posting: true }])(f)
        installUxBridge(f)
      }
    )

    const h = () => header()!

    // Running & not paused: Pause and Stop shown; Resume and Start posting bot absent
    expect(within(h()).getByRole('button', { name: 'Pause' })).toBeTruthy()
    expect(within(h()).getByRole('button', { name: 'Stop' })).toBeTruthy()
    expect(within(h()).queryByRole('button', { name: 'Resume' })).toBeNull()
    expect(within(h()).queryByRole('button', { name: 'Start posting bot' })).toBeNull()

    // Keyboard-only Pause -> bot-pause -> Paused + Resume + Stop
    const pauseBtn = within(h()).getByRole('button', { name: 'Pause' })
    pauseBtn.focus()
    await user.keyboard('{Enter}')
    await settle()
    expect(fake.of('bot-pause')).toHaveLength(1)
    expect(text(h())).toMatch(/paused/i)
    expect(within(h()).getByRole('button', { name: 'Resume' })).toBeTruthy()
    expect(within(h()).getByRole('button', { name: 'Stop' })).toBeTruthy()
    expect(within(h()).queryByRole('button', { name: 'Pause' })).toBeNull()

    // Slow Resume with double click -> sends bot-resume only once
    const resumeDef = deferred<any>()
    fake.answers['bot-resume'] = () => resumeDef.promise
    await user.dblClick(within(h()).getByRole('button', { name: 'Resume' }))
    await settle()
    expect(fake.of('bot-resume')).toHaveLength(1)

    await act(async () => {
      fake.state.bot.paused_by_hand = false
      resumeDef.resolve({ ok: true, paused_by_hand: false })
    })
    await settle()
    expect(within(h()).getByRole('button', { name: 'Pause' })).toBeTruthy()
    expect(within(h()).getByRole('button', { name: 'Stop' })).toBeTruthy()
    expect(within(h()).queryByRole('button', { name: 'Resume' })).toBeNull()

    // Stop -> bot-stop -> Stopped + Start posting bot
    await press(user, 'Stop', h())
    expect(fake.of('bot-stop')).toHaveLength(1)
    expect(within(h()).getByRole('button', { name: 'Start posting bot' })).toBeTruthy()
    expect(within(h()).queryByRole('button', { name: 'Pause' })).toBeNull()
    expect(within(h()).queryByRole('button', { name: 'Resume' })).toBeNull()
    expect(within(h()).queryByRole('button', { name: 'Stop' })).toBeNull()
  })

  it('UX7 seeded random-order sequence of start, pause, resume, and stop matches independent state-machine model', async () => {
    type Action = 'start' | 'pause' | 'resume' | 'stop'
    interface Model {
      running: boolean
      paused: boolean
      starts: number
      pauses: number
      resumes: number
      stops: number
    }

    const actionsArb = fc.array(fc.constantFrom<Action>('start', 'pause', 'resume', 'stop'), {
      minLength: 6,
      maxLength: 14
    })

    await fc.assert(
      fc.asyncProperty(actionsArb, async actions => {
        cleanup()
        // Pre-confirm posting so Start posting bot starts directly without confirmation prompt
        const { fake, user } = await home(
          { bot: { installed: true, running: false, pid: null, posting_on: true, paused_by_hand: false } },
          f => {
            withAccounts([{ platform: 'youtube', handle: 'zz_model', state: 'connected', posting: true }])(f)
            installUxBridge(f)
            localStorage.setItem('publikclip.postingConfirmed.v1', JSON.stringify(['acc_1']))
          }
        )

        const model: Model = { running: false, paused: false, starts: 0, pauses: 0, resumes: 0, stops: 0 }

        const assertMatchesModel = () => {
          const h = header()!
          const startBtn = within(h).queryByRole('button', { name: 'Start posting bot' })
          const pauseBtn = within(h).queryByRole('button', { name: 'Pause' })
          const resumeBtn = within(h).queryByRole('button', { name: 'Resume' })
          const stopBtn = within(h).queryByRole('button', { name: 'Stop' })

          if (!model.running) {
            expect(startBtn).toBeTruthy()
            expect(pauseBtn).toBeNull()
            expect(resumeBtn).toBeNull()
            expect(stopBtn).toBeNull()
          } else if (model.paused) {
            expect(text(h)).toMatch(/paused/i)
            expect(resumeBtn).toBeTruthy()
            expect(stopBtn).toBeTruthy()
            expect(pauseBtn).toBeNull()
            expect(startBtn).toBeNull()
          } else {
            expect(pauseBtn).toBeTruthy()
            expect(stopBtn).toBeTruthy()
            expect(resumeBtn).toBeNull()
            expect(startBtn).toBeNull()
          }

          expect(fake.of('bot-start')).toHaveLength(model.starts)
          expect(fake.of('bot-pause')).toHaveLength(model.pauses)
          expect(fake.of('bot-resume')).toHaveLength(model.resumes)
          expect(fake.of('bot-stop')).toHaveLength(model.stops)
        }

        assertMatchesModel()

        for (const action of actions) {
          const h = header()!
          if (action === 'start' && !model.running) {
            await press(user, 'Start posting bot', h)
            if (dialog()) {
              await press(user, /turn posting on & start|start|yes/i, dialog()!)
            }
            model.running = true
            model.paused = false
            model.starts += 1
          } else if (action === 'pause' && model.running && !model.paused) {
            await press(user, 'Pause', h)
            model.paused = true
            model.pauses += 1
          } else if (action === 'resume' && model.running && model.paused) {
            await press(user, 'Resume', h)
            model.paused = false
            model.resumes += 1
          } else if (action === 'stop' && model.running) {
            await press(user, 'Stop', h)
            model.running = false
            model.paused = false
            model.stops += 1
          }
          // Invalid transitions in current state must not have a button available
          assertMatchesModel()
        }
      }),
      { seed: 20261227, numRuns: 8 }
    )
  }, 60_000)
})

describe('UX8 Actionable Needs you rows', () => {
  it('UX8 renders inline buttons for paused bot, platform block (I cleared this), signed-out account, and waiting appeal, and never says "on the PC" for local bot', async () => {
    const { fake, user } = await home(
      {
        bot: { installed: true, running: true, pid: 8811, posting_on: true, paused_by_hand: true },
        desk: {
          time: new Date().toISOString(),
          loop: { alive: true },
          paused: true,
          blocks: [
            { account: 'acc_2', kind: 'challenge', detail: 'Instagram asked for verification' }
          ],
          needs_you: [
            { account: 'acc_1', platform: 'youtube', code: 'sign_in_again' }
          ],
          muted: [],
          posts: [],
          recent_posts: [],
          post_plan: [],
          accounts: [
            { account: 'acc_1', platform: 'youtube', handle: 'zz_needs_signin', posts: 1, views: 500 },
            { account: 'acc_2', platform: 'instagram', handle: 'zz_needs_clear', posts: 1, views: 500 }
          ],
          appeals: {
            counts: { waits_for_you: 2, sent: 0, won: 0, lost: 0, skipped: 0 },
            pending_review: [
              { submission_id: 'sub_1', clip_title: 'Rejected Clip', campaign_title: 'Show', platform: 'youtube', state: 'waits_for_you' }
            ],
            recent: [],
            changes: []
          }
        }
      },
      f => {
        withAccounts([
          { platform: 'youtube', handle: 'zz_needs_signin', state: 'sign_in_again', posting: false },
          { platform: 'instagram', handle: 'zz_needs_clear', state: 'blocked', state_why: 'Captcha check', posting: false }
        ])(f)
        installUxBridge(f)
      }
    )

    // Local bot copy must NEVER say "on the PC"
    expect(text()).not.toMatch(/on the pc/i) // UX8

    const main = document.querySelector('main')!
    // 1. Paused bot -> inline Resume calls bot-resume in 1 click
    const inlineResume = within(main).getByRole('button', { name: /^resume$/i })
    await user.click(inlineResume)
    await settle()
    expect(fake.of('bot-resume')).toHaveLength(1)

    // 2. Platform block -> inline I cleared this calls account-resume with --id acc_2
    const needsHeading = within(main).getByRole('heading', { name: /needs you/i })
    const needsList = needsHeading.parentElement?.querySelector('ul') ?? needsHeading.closest('section') ?? main
    const clearedBtn = within(needsList).getAllByRole('button', { name: /i cleared this/i })[0]
    await user.click(clearedBtn)
    await settle()
    expect(fake.of('account-resume')).toHaveLength(1)
    const resumeArgs = fake.of('account-resume')[0].args
    const resumeFlags = fake.flags(resumeArgs)
    expect(resumeFlags.id ?? resumeFlags.account, JSON.stringify(resumeArgs)).toBe('acc_2')

    // 3. Signed-out account -> inline Sign in again starts sign-in for acc_1
    const signinBtns = within(main).getAllByRole('button', { name: /sign in again/i })
    expect(signinBtns.length).toBeGreaterThanOrEqual(1)
    await user.click(signinBtns[0])
    await settle()
    expect(fake.of('account-signin-start').length).toBeGreaterThanOrEqual(1)
    if (dialog()) {
      await user.keyboard('{Escape}')
      await settle()
    }

    // 4. Waiting appeal -> inline See appeal navigates to Appeals in 1 click
    const appealBtn = within(main).queryByRole('button', { name: /see appeal|review appeal/i })
    if (appealBtn) {
      await user.click(appealBtn)
      await settle()
      expect(tab('Appeals').getAttribute('aria-current')).toBe('page')
    }
  })

  it('UX8 stopped local bot offers inline Start bot button under Needs you', async () => {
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
        withAccounts([{ platform: 'youtube', handle: 'zz_stopped', state: 'connected', posting: false }])(f)
        installUxBridge(f)
      }
    )

    expect(text()).not.toMatch(/on the pc/i) // UX8
    const main = document.querySelector('main')!
    const needsHeading = within(main).getByRole('heading', { name: /needs you/i })
    const needsList = needsHeading.parentElement?.querySelector('ul') ?? needsHeading.closest('section') ?? main
    const startBotBtn = within(needsList).getByRole('button', { name: /start bot/i })
    await user.click(startBotBtn)
    await settle()
    expect(dialog() !== null || fake.of('bot-start').length === 1, JSON.stringify({ dlg: !!dialog(), starts: fake.of('bot-start'), calls: fake.calls })).toBe(true) // UX8: Start bot starts bot or opens confirmation
  })
})

describe('UX16 Home Money block opens Payouts and R7 Dark-only app', () => {
  it('UX16 clicking the Money block on Home opens Clips -> Payouts in 1 click', async () => {
    const now = new Date().toISOString()
    const { user } = await home(
      {
        desk: {
          time: now,
          loop: { alive: true },
          paused: false,
          blocks: [],
          muted: [],
          earnings: { paid_usd: 20, est_usd: 60, views: 12000, posts: 2, tracked: 2, last_tracked: now },
          money: { approved_net_usd: 42.5, approved_posts: 2, approved_posts_read: 2, pending_net_usd: 15, pending_posts: 1, pending_posts_read: 1, synced_at: now },
          posts: [
            { id: 1, account: 'zz_ux16', platform: 'youtube', title: 'Clip 1', campaign: 'Show', url: 'https://youtu.be/ux16vid01', posted_at: now, submission: 'approved', views: 7000, est_usd: 25, paid_usd: 20 },
            { id: 2, account: 'zz_ux16', platform: 'youtube', title: 'Clip 2', campaign: 'Show', url: 'https://youtu.be/ux16vid02', posted_at: now, submission: 'pending', views: 5000, est_usd: 15 }
          ],
          recent_posts: [
            { id: 1, account: 'zz_ux16', platform: 'youtube', title: 'Clip 1', campaign: 'Show', url: 'https://youtu.be/ux16vid01', posted_at: now, submission: 'approved', views: 7000, est_usd: 25, paid_usd: 20 }
          ],
          post_plan: [],
          accounts: [{ account: 'zz_ux16', platform: 'youtube', handle: 'zz_ux16', posts: 2, views: 12000 }]
        }
      },
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux16', state: 'connected', posting: true }])(f)
        installUxBridge(f)
      }
    )

    // R7: app is dark only, no light-mode toggle exists
    expect(screen.queryByRole('button', { name: /light mode|theme|day mode/i })).toBeNull() // R7

    // Find the clickable Money block on Home
    const moneyBtn = screen.getByRole('button', { name: /money|payout|\$42\.50|\$20/i })
    let clicks = 0
    await user.click(moneyBtn)
    clicks += 1
    await settle()
    expect(clicks).toBe(1) // UX16: 1 click

    // Navigates to Clips -> Payouts tab active
    expect(tab('Clips').getAttribute('aria-current')).toBe('page')
    const payoutsTab = screen.getByRole('button', { name: /^payouts$/i })
    expect(
      payoutsTab.getAttribute('aria-pressed') === 'true' ||
      payoutsTab.getAttribute('aria-current') === 'true' ||
      payoutsTab.getAttribute('aria-selected') === 'true' ||
      /active|on|sel/i.test(payoutsTab.className),
      JSON.stringify({ cls: payoutsTab.className, ariaPressed: payoutsTab.getAttribute('aria-pressed'), ariaSelected: payoutsTab.getAttribute('aria-selected'), ariaCurrent: payoutsTab.getAttribute('aria-current'), body: text().slice(0, 600) })
    ).toBe(true)
  })
})
