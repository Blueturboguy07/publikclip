// @vitest-environment jsdom
// BR6, BR7: Failed automatic bot restart shows "Restart failed" in the top bar,
// displays the error text with role="alert", keeps Start usable (really invoking bot-start),
// clears the error after a good start, and opens no dialog.
import { cleanup, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  dialog,
  header,
  home,
  installUxBridge,
  press,
  settle,
  text,
  withAccounts
} from './ux-kit'

afterEach(cleanup)

describe('BR6 Failed bot restart on app start', () => {
  it('BR6 shows Restart failed and role=alert error with no dialog, keeps Start usable, calls bot-start, and clears error after good start', async () => {
    const errMsg = 'Could not stop the old bot process after updating.'
    const { fake, user } = await home(
      {
        bot: {
          installed: true,
          running: false,
          pid: null,
          posting_on: true,
          paused_by_hand: false,
          code_version: 'a'.repeat(64),
          running_code_version: null,
          posting: false,
          restart_error: errMsg
        }
      },
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_br6_yt', state: 'connected', posting: true }])(f)
        installUxBridge(f)
        localStorage.setItem('publikclip.postingConfirmed.v1', JSON.stringify(['acc1']))
        const origStart = f.answers['bot-start']
        f.answers['bot-start'] = (...args: unknown[]) => {
          f.state.bot.restart_error = null
          return origStart(...args)
        }
      }
    )

    const h = () => header()!

    // No dialog opened on failed restart (BR6, BR7).
    expect(dialog()).toBeNull()
    expect(document.querySelectorAll('dialog[open]')).toHaveLength(0)

    // Top bar bot state says "Restart failed" and has no em dash.
    const barText = text(h())
    expect(barText).toContain('Restart failed')
    expect(barText).not.toContain('\u2014')

    // Error text is shown in an element with role="alert".
    const alerts = within(h()).getAllByRole('alert')
    expect(alerts.some(el => text(el).includes(errMsg))).toBe(true)

    // Start button is visible and enabled, and clicking it really calls bot-start.
    const startBtn = within(h()).getByRole('button', { name: /start/i }) as HTMLButtonElement
    expect(startBtn.disabled).toBe(false)

    await user.click(startBtn)
    await settle()
    if (dialog()) {
      await press(user, /turn posting on & start|start/i, dialog()!)
    }

    expect(fake.of('bot-start')).toHaveLength(1)

    // After a good start, the bot is running and both "Restart failed" and the alert are gone.
    expect(text(h())).not.toContain('Restart failed')
    expect(text(h())).not.toContain(errMsg)
    const remainingAlerts = within(h()).queryAllByRole('alert')
    expect(remainingAlerts.some(el => text(el).includes(errMsg))).toBe(false)
    expect(dialog()).toBeNull()
  })

  it('BR6 does not show Restart failed or restart alert when restart_error is absent or null', async () => {
    await home(
      {
        bot: {
          installed: true,
          running: false,
          pid: null,
          posting_on: true,
          paused_by_hand: false,
          code_version: 'b'.repeat(64),
          running_code_version: null,
          posting: false,
          restart_error: null
        }
      },
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_br6_clean', state: 'connected', posting: true }])(f)
        installUxBridge(f)
      }
    )

    const h = header()!
    expect(text(h)).not.toContain('Restart failed')
    expect(within(h).queryByRole('alert')).toBeNull()
    expect(dialog()).toBeNull()
  })

  it('BR6 keeps Start usable when restart failed even before posting is confirmed on accounts', async () => {
    const errMsg = 'Bot could not start on the updated code.'
    const { fake, user } = await home(
      {
        bot: {
          installed: true,
          running: false,
          pid: null,
          posting_on: false,
          paused_by_hand: false,
          code_version: 'c'.repeat(64),
          running_code_version: null,
          posting: false,
          restart_error: errMsg
        }
      },
      f => {
        withAccounts([{ platform: 'instagram', handle: 'zz_br6_ig', state: 'connected', posting: false }])(f)
        installUxBridge(f)
        const origStart = f.answers['bot-start']
        f.answers['bot-start'] = (...args: unknown[]) => {
          f.state.bot.restart_error = null
          return origStart(...args)
        }
      }
    )

    const h = () => header()!
    expect(dialog()).toBeNull()
    expect(text(h())).toContain('Restart failed')
    expect(within(h()).getAllByRole('alert').some(el => text(el).includes(errMsg))).toBe(true)

    const startBtn = within(h()).getByRole('button', { name: /start/i }) as HTMLButtonElement
    expect(startBtn.disabled).toBe(false)
    await user.click(startBtn)
    await settle()

    if (dialog()) {
      await press(user, /turn posting on & start|start/i, dialog()!)
    }

    expect(fake.of('bot-start')).toHaveLength(1)
    expect(text(h())).not.toContain('Restart failed')
    expect(text(h())).not.toContain(errMsg)
  })
})

describe('BR6 Recovery and retry behavior', () => {
  it('BR6 keeps Start usable and no dialog open if a manual start attempt fails, then clears once a later start succeeds', async () => {
    const errMsg = 'Old bot did not stop in time.'
    let failFirst = true
    const { fake, user } = await home(
      {
        bot: {
          installed: true,
          running: false,
          pid: null,
          posting_on: true,
          paused_by_hand: false,
          code_version: 'd'.repeat(64),
          running_code_version: null,
          posting: false,
          restart_error: errMsg
        }
      },
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_br6_retry', state: 'connected', posting: true }])(f)
        installUxBridge(f)
        localStorage.setItem('publikclip.postingConfirmed.v1', JSON.stringify(['acc1']))
        const origStart = f.answers['bot-start']
        f.answers['bot-start'] = (...args: unknown[]) => {
          if (failFirst) {
            failFirst = false
            return { ok: false, code: 'start_failed', error: 'Temporary launch failure.' }
          }
          f.state.bot.restart_error = null
          return origStart(...args)
        }
      }
    )

    const h = () => header()!
    expect(dialog()).toBeNull()
    expect(text(h())).toContain('Restart failed')
    expect(within(h()).getAllByRole('alert').some(el => text(el).includes(errMsg))).toBe(true)

    // First manual start fails -> user can still retry and start succeeds on second attempt.
    await user.click(within(h()).getByRole('button', { name: /start/i }))
    await settle()
    if (dialog()) {
      await press(user, /turn posting on & start|start/i, dialog()!)
    }
    expect(fake.of('bot-start')).toHaveLength(1)

    // Retry from whichever start control is active (inline dialog retry or top bar Start).
    if (dialog()) {
      const retryInDialog = within(dialog()!).getByRole('button', { name: /turn posting on & start|start/i }) as HTMLButtonElement
      expect(retryInDialog.disabled).toBe(false)
      await user.click(retryInDialog)
      await settle()
    } else {
      const retryBtn = within(h()).getByRole('button', { name: /start/i }) as HTMLButtonElement
      expect(retryBtn.disabled).toBe(false)
      await user.click(retryBtn)
      await settle()
    }

    expect(fake.of('bot-start')).toHaveLength(2)
    expect(dialog()).toBeNull()
    expect(text(h())).not.toContain('Restart failed')
    expect(text(h())).not.toContain(errMsg)
  })
})
