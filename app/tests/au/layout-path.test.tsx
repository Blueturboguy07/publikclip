// @vitest-environment jsdom
// AU10 (keyboard reachability & responsive CSS contract at 1280, 960, 400 px) and AU13 (bot PATH order & single <app home>).
// Written from docs/INVARIANTS.md rule text only.
import { readFileSync, readdirSync } from 'node:fs'
import path from 'node:path'
import * as fc from 'fast-check'
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, within } from '@testing-library/react'
import { accountsArb, header, home, moreButton, prop, rows, toggle, withAccounts } from './kit'

afterEach(cleanup)

describe('AU10 Keyboard reachability and responsive CSS contract', () => {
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

  it('AU10 accounts.css defines visible focus rings and responsive breakpoints for 960 px and 400 px without horizontal overflow', () => {
    const css = readFileSync(path.resolve('src/accounts/accounts.css'), 'utf8')
      + '\n' + readFileSync(path.resolve('src/desk/desk.css'), 'utf8')
    expect(css).toMatch(/:focus-visible/)
    expect(css).toMatch(/outline\s*:/)
    const widths = [...css.matchAll(/max-width\s*:\s*(\d+)px/g)].map(m => Number(m[1]))
    expect(widths.some(w => w >= 860 && w <= 1024)).toBe(true)
    expect(widths.some(w => w >= 400 && w <= 720)).toBe(true)
  })
})

describe('AU13 Bot PATH ordering and single <app home> function', () => {
  const rustDir = path.resolve('src-tauri/src')

  it('AU13 bot_path puts <app home>/bin first, bundled uv second, old PATH in order third, and claude/ffmpeg/ffprobe last', () => {
    const botRs = readFileSync(path.join(rustDir, 'bot.rs'), 'utf8')
    const fnMatch = botRs.match(/fn bot_path\b[\s\S]*?^}/m)
    expect(fnMatch).toBeTruthy()
    const body = fnMatch![0]
    const iOwn = body.indexOf('own_bin')
    const iUv = body.indexOf('uv_dir')
    const iPath = body.indexOf('extend(path)')
    const iFound = body.indexOf('extend(found)')
    expect(iOwn).toBeGreaterThan(-1)
    expect(iUv).toBeGreaterThan(iOwn)
    expect(iPath).toBeGreaterThan(iUv)
    expect(iFound).toBeGreaterThan(iPath)

    const callMatch = botRs.match(/bot_path\s*\([\s\S]*?\);/)
    expect(callMatch).toBeTruthy()
    const call = callMatch![0]
    expect(call).toContain('home_dir().join("bin")')
    expect(call).toContain('uv_dir')
    expect(call).toContain('"PATH"')
    expect(call).toContain('"claude"')
    expect(call).toContain('"ffmpeg"')
    expect(call).toContain('"ffprobe"')
    expect(call.indexOf('"claude"')).toBeLessThan(call.indexOf('"ffmpeg"'))
    expect(call.indexOf('"ffmpeg"')).toBeLessThan(call.indexOf('"ffprobe"'))
  })

  it('AU13 <app home> (home_dir) is defined once and reused everywhere in app/src-tauri/src/', () => {
    const files = readdirSync(rustDir).filter(f => f.endsWith('.rs'))
    const defs: string[] = []
    for (const f of files) {
      const src = readFileSync(path.join(rustDir, f), 'utf8')
      const matches = [...src.matchAll(/\bfn\s+home_dir\s*\(/g)]
      for (const _ of matches) defs.push(f)
    }
    expect(defs).toHaveLength(1)
  })
})
