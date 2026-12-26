// @vitest-environment jsdom
import * as fc from 'fast-check'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const opener = vi.fn(async (_u: string) => {})
vi.mock('@tauri-apps/plugin-opener', () => ({ openUrl: (u: string) => opener(u) }))

import { httpsOnly } from '../src/desk/model'
import { openLink } from '../src/desk/source'

const windowOpen = vi.fn()
beforeEach(() => { opener.mockClear(); windowOpen.mockClear(); window.open = windowOpen })
const opened = () => opener.mock.calls.length + windowOpen.mock.calls.length

describe('OS6', () => {
  const other = fc.oneof(
    fc.webPath().map(p => `http://example.com${p}`),
    fc.constantFrom('javascript:alert(1)', 'file:///etc/passwd', 'data:text/html,x', 'ftp://example.com/a', '//example.com', 'example.com', '', ' https-not', 'httpsx://example.com')
  )
  it('OS6 only https addresses are kept and opened', async () => {
    fc.assert(fc.property(other, u => { expect(httpsOnly(u)).toBeNull() }))
    for (const u of fc.sample(other, { seed: 20261224, numRuns: 60 })) openLink(u)
    await new Promise(r => setTimeout(r, 50))
    expect(opened()).toBe(0)
  })
  it('OS6 an https address is opened', async () => {
    openLink('https://example.com/a')
    await new Promise(r => setTimeout(r, 50))
    expect(opened()).toBe(1)
  })
  it('OS6 things that are not text are no address', () => {
    for (const v of [null, undefined, 5, {}, []]) expect(httpsOnly(v)).toBeNull()
  })
})
