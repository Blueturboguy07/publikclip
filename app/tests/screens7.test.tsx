// @vitest-environment jsdom
// Gaps that the mutation run on bef2ab7 showed: views of no post read, and saved data that is not a status.
import { act, cleanup, screen } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/api', async o => ({ ...(await o<object>()), api: (await import('./fakes')).fakeApi }))
vi.mock('../src/desk/source', async () => {
  const f = await import('./fakes')
  return { readDesk: () => f.bot.read(), openLink: (u: string) => f.bot.open(u) }
})
vi.mock('@tauri-apps/api/event', () => ({ listen: async () => () => {} }))

import { bot, failed, ok, resetFakes } from './fakes'
import { show } from './harness'
import { world } from './world'

beforeEach(() => { resetFakes(); localStorage.clear() })
afterEach(() => cleanup())
const settled = () => act(async () => { await new Promise(r => setTimeout(r, 100)) })

describe('OP4 views of no post read', () => {
  it('OP4 with no post read the total of views is not a zero', async () => {
    const s = world()
    s.earnings = { ...s.earnings, views: 0, tracked: 0, posts: 5 }
    bot.read.mockResolvedValue(ok(s))
    show('home')
    await screen.findByText(/Bot reported/)
    await settled()
    expect(document.body.textContent).toMatch(/Unknown\s*views/)
    expect(document.body.textContent).not.toMatch(/(^|[^\d,])0 views/)
  })
})

describe('BR1 damaged saved data', () => {
  it('BR1 saved data that is valid JSON but no status gives the reason and Try again', async () => {
    const damaged = fc.oneof(fc.integer(), fc.boolean(), fc.string(), fc.array(fc.integer(), { maxLength: 3 }), fc.constant(null)).map(v => JSON.stringify(v))
    await fc.assert(fc.asyncProperty(damaged, async saved => {
      cleanup()
      localStorage.setItem('desk.readable', '1')
      localStorage.setItem('desk.last', saved)
      bot.read.mockResolvedValue(failed('Made-up: the line is down'))
      show('home')
      await settled()
      expect(document.body.textContent).toContain('Made-up: the line is down')
      expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy()
      expect(document.body.textContent).not.toMatch(/Bot reported|Showing the last read/)
      expect(screen.queryByLabelText('Money')).toBeNull()
    }), { numRuns: 30, examples: [['5'], ['"text"'], ['[]'], ['true']] })
  }, 60_000)
})
