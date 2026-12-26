// @vitest-environment jsdom
// AU7, AU12 (running = null): Header bot control and disambiguation.
// Written from docs/INVARIANTS.md rule text only.
import * as fc from 'fast-check'
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, within } from '@testing-library/react'
import { NO_BOT, header, home, press, prop, text, withAccounts } from './kit'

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
  it('AU7 AU12 top bar disambiguates both remote+local, remote-only, and local-only across running = true | false | null', async () => {
    const arb = fc.record({
      mode: fc.constantFrom('both', 'remote_only', 'local_only'),
      running: fc.constantFrom(true, false, null),
      ageMin: fc.integer({ min: 1, max: 120 })
    })
    await prop(arb, async ({ mode, running, ageMin }) => {
      if (mode === 'both') {
        await home({
          bot: { installed: true, running, pid: running ? 4242 : null, posting_on: false },
          remote: remoteDoc(ageMin)
        })
        const h = header()!
        const s = text(h)
        expect(s).toMatch(/Remote bot, /)
        if (running === true) {
          expect(s).toContain('This computer: running')
          expect(within(h).getByRole('button', { name: 'Stop' })).toBeTruthy()
        } else if (running === false) {
          expect(s).toContain('This computer: stopped')
          expect(within(h).getByRole('button', { name: 'Start' })).toBeTruthy()
        } else {
          // AU12: running = null is "Unknown" with Start offered, never "Running" or "Stopped"
          expect(s).toMatch(/Unknown/i)
          expect(s).not.toMatch(/running|stopped/i)
          expect(within(h).getByRole('button', { name: 'Start' })).toBeTruthy()
        }
      } else if (mode === 'remote_only') {
        await home({ bot: NO_BOT, remote: remoteDoc(ageMin) })
        const h = header()!
        const s = text(h)
        expect(s).toMatch(/Bot reported /)
        expect(s).not.toContain('This computer')
        expect(within(h).queryByRole('button', { name: 'Start' })).toBeNull()
        expect(within(h).queryByRole('button', { name: 'Stop' })).toBeNull()
      } else {
        // local_only: local bot installed, no remote bot snapshot
        await home({
          bot: { installed: true, running, pid: running ? 4242 : null, posting_on: false },
          remote: null
        }, () => { localStorage.setItem('desk.readable', '1') })
        const h = header()!
        const s = text(h)
        expect(s).not.toContain('Remote bot')
        expect(s).not.toContain('Bot reported')
        if (running === true) {
          expect(s).toContain('Running')
          expect(within(h).getByRole('button', { name: 'Stop' })).toBeTruthy()
        } else if (running === false) {
          expect(s).toContain('Stopped')
          expect(within(h).getByRole('button', { name: 'Start' })).toBeTruthy()
        } else {
          // AU12: running = null is "Unknown" with Start offered, never "Running" or "Stopped"
          expect(s).toContain('Unknown')
          expect(s).not.toMatch(/Running|Stopped/)
          expect(within(h).getByRole('button', { name: 'Start' })).toBeTruthy()
        }
      }
    }, 12)
  }, 120_000)

  it('AU7 Start calls bot-start and Stop calls bot-stop on a local bot', async () => {
    const { fake, user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      withAccounts([{ platform: 'youtube', handle: 'zz_botbar', state: 'connected', posting: false }])
    )
    await press(user, 'Start', header()!)
    expect(fake.of('bot-start')).toHaveLength(1)
    expect(within(header()!).getByRole('button', { name: 'Stop' })).toBeTruthy()

    await press(user, 'Stop', header()!)
    expect(fake.of('bot-stop')).toHaveLength(1)
    expect(within(header()!).getByRole('button', { name: 'Start' })).toBeTruthy()
  })
})
