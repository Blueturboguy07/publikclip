// @vitest-environment jsdom
// AU10 keyboard reachability on Home.
// Written from docs/INVARIANTS.md rule text only.
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, within } from '@testing-library/react'
import { accountsArb, header, home, moreButton, prop, rows, toggle, withAccounts } from './kit'

afterEach(cleanup)

describe('AU10 Keyboard reachability', () => {
  it('AU10 every control on Home is keyboard-reachable (native button/switch, never tabIndex < 0)', async () => {
    await prop(accountsArb(1, 3), async list => {
      await home({}, withAccounts(list))
      const controls: HTMLElement[] = [
        ...within(header()!).getAllByRole('button'),
        ...rows().flatMap(r => [toggle(r), moreButton(r), ...within(r).getAllByRole('button')])
      ]
      expect(controls.length).toBeGreaterThan(0)
      for (const el of controls) {
        expect(el.tabIndex).toBeGreaterThanOrEqual(0)
      }
    }, 8)
  }, 90_000)

})
