// @vitest-environment jsdom
// AU7, AU12 (running = null): Header bot control and disambiguation.
// Written from docs/INVARIANTS.md rule text only.
import * as fc from 'fast-check'
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, within } from '@testing-library/react'
import { NO_BOT, dialog, header, home, press, prop, text, withAccounts } from './kit'

afterEach(cleanup)

const remoteDoc = (ageMin: number) => ({
  time: new Date(Date.now() - ageMin * 60_000).toISOString(),
  loop: { alive: true },
  paused: false,
  blocks: [],
  muted: [],
  posts: [],
  recent_posts: [],
  post_plan: [],
  accounts: []
})

describe('AU7 Header bot control and disambiguation, and AU12 running = null', () => {
  it('AU7 AU12 R2 UX7 top bar disambiguates both remote+local, remote-only, and local-only across running = true | false | null', async () => {
    const arb = fc.record({
      mode: fc.constantFrom('both', 'remote_only', 'local_only'),
      running: fc.constantFrom(true, false, null),
      hasReady: fc.boolean(),
      ageMin: fc.integer({ min: 1, max: 120 })
    })
    await prop(arb, async ({ mode, running, hasReady, ageMin }) => {
      const prep = hasReady
        ? withAccounts([{ platform: 'youtube', handle: 'zz_botbar_ready', state: 'connected', posting: false }])
        : undefined
      if (mode === 'both') {
        await home({
          bot: { installed: true, running, pid: running ? 4242 : null, posting_on: false },
          remote: remoteDoc(ageMin)
        }, prep)
        const h = header()!
        const s = text(h)
        expect(s).toMatch(/Remote bot, /)
        if (running === true) {
          expect(s).toContain('This computer: running')
          expect(within(h).getByRole('button', { name: 'Stop' })).toBeTruthy()
          expect(within(h).getByRole('button', { name: 'Pause' })).toBeTruthy() // UX7
        } else if (running === false) {
          expect(s).toContain('This computer: stopped')
          if (hasReady) {
            expect(within(h).getByRole('button', { name: 'Start posting bot' })).toBeTruthy() // R2
          } else {
            expect(within(h).queryByRole('button', { name: 'Start posting bot' })).toBeNull() // R2
          }
        } else {
          // AU12 + R2: running = null is "Unknown" with "Start posting bot" offered only when a connected account can post
          expect(s).toMatch(/Unknown/i)
          expect(s).not.toMatch(/running|stopped/i)
          if (hasReady) {
            expect(within(h).getByRole('button', { name: 'Start posting bot' })).toBeTruthy() // R2
          } else {
            expect(within(h).queryByRole('button', { name: 'Start posting bot' })).toBeNull() // R2
          }
        }
      } else if (mode === 'remote_only') {
        await home({ bot: NO_BOT, remote: remoteDoc(ageMin) }, prep)
        const h = header()!
        const s = text(h)
        expect(s).toMatch(/Bot reported /)
        expect(s).not.toContain('This computer')
        expect(within(h).queryByRole('button', { name: 'Start posting bot' })).toBeNull() // R2
        expect(within(h).queryByRole('button', { name: 'Stop' })).toBeNull()
      } else {
        // local_only: local bot installed, no remote bot snapshot
        await home({
          bot: { installed: true, running, pid: running ? 4242 : null, posting_on: false },
          remote: null
        }, f => {
          localStorage.setItem('desk.readable', '1')
          prep?.(f)
        })
        const h = header()!
        const s = text(h)
        expect(s).not.toContain('Remote bot')
        expect(s).not.toContain('Bot reported')
        if (running === true) {
          expect(s).toContain('Running')
          expect(within(h).getByRole('button', { name: 'Stop' })).toBeTruthy()
          expect(within(h).getByRole('button', { name: 'Pause' })).toBeTruthy() // UX7
        } else if (running === false) {
          expect(s).toContain('Stopped')
          if (hasReady) {
            expect(within(h).getByRole('button', { name: 'Start posting bot' })).toBeTruthy() // R2
          } else {
            expect(within(h).queryByRole('button', { name: 'Start posting bot' })).toBeNull() // R2
          }
        } else {
          // AU12 + R2: running = null is "Unknown" with "Start posting bot" offered only when a connected account can post
          expect(s).toContain('Unknown')
          expect(s).not.toMatch(/Running|Stopped/)
          if (hasReady) {
            expect(within(h).getByRole('button', { name: 'Start posting bot' })).toBeTruthy() // R2
          } else {
            expect(within(h).queryByRole('button', { name: 'Start posting bot' })).toBeNull() // R2
          }
        }
      }
    }, 12)
  }, 120_000)

  it('AU7 R2 UX6 UX7 Start posting bot calls bot-start (after one-confirm) and Stop calls bot-stop on a local bot', async () => {
    const { fake, user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      withAccounts([{ platform: 'youtube', handle: 'zz_botbar', state: 'connected', posting: false }])
    )
    await press(user, 'Start posting bot', header()!) // R2
    // UX6: when posting is off on all ready accounts, Start posting bot opens the one-confirm dialog
    const d = dialog()
    expect(d).toBeTruthy() // UX6
    await press(user, /turn posting on & start/i, d!) // UX6
    expect(fake.of('bot-start')).toHaveLength(1)
    expect(within(header()!).getByRole('button', { name: 'Stop' })).toBeTruthy()
    expect(within(header()!).getByRole('button', { name: 'Pause' })).toBeTruthy() // UX7

    await press(user, 'Stop', header()!)
    expect(fake.of('bot-stop')).toHaveLength(1)
    expect(within(header()!).getByRole('button', { name: 'Start posting bot' })).toBeTruthy() // R2
  })
})
