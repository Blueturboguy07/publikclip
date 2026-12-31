// @vitest-environment jsdom
// First run (Onboarding) multi-link business context tests:
// - Add 4 links via Read
// - Remove a link in the MIDDLE (2nd link) -> exact remove args for that link only, 1st/3rd/4th remain intact
// - Read one link again (3rd link) -> exact read args for that link, no corruption of 1st or 4th
// - Persist surviving list after Continue -> Home -> Studio -> Home
import { cleanup, fireEvent, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { installStatefulUxBridge, open, settle, tab, text } from './ux-c-kit'

afterEach(cleanup)

function installMultiLinkBusinessContext(f: any) {
  let seq = 0
  const sources: any[] = []
  const log: Array<{ argv: string[] }> = []

  f.answers['business_context_tool'] = (args: { args?: string[] }) => {
    const argv = args?.args ?? []
    log.push({ argv })
    const cmd = argv[0]
    if (cmd === 'list') {
      return { ok: true, sources: [...sources] }
    }
    if (cmd === 'read' || cmd === 'add') {
      const inputIdx = argv.indexOf('--input')
      const input = inputIdx >= 0 ? argv[inputIdx + 1] : (argv[1] ?? '')
      const existing = sources.find(s => s.input === input || s.url === input)
      if (existing) {
        existing.summary = `Re-read summary for ${input}`
        existing.fetched_at = Date.now()
        return { ok: true, source: existing, sources: [...sources] }
      }
      seq += 1
      const src = {
        id: `bc_${seq}`,
        kind: input.startsWith('@') ? 'instagram' : 'website',
        input,
        url: input.startsWith('@') ? `https://instagram.com/${input.slice(1)}` : input,
        handle: input.startsWith('@') ? input : null,
        name: input,
        summary: `Summary ${seq} for ${input}`,
        posts_count: seq,
        best_post: null,
        fetched_at: Date.now()
      }
      sources.push(src)
      return { ok: true, source: src, sources: [...sources] }
    }
    if (cmd === 'refresh') {
      const idIdx = argv.indexOf('--id')
      const target = idIdx >= 0 ? argv[idIdx + 1] : (argv[1] ?? '')
      const existing = sources.find(s => s.id === target || s.input === target || s.url === target)
      if (existing) {
        existing.summary = `Re-read summary for ${existing.input}`
        existing.fetched_at = Date.now()
        return { ok: true, source: existing, sources: [...sources] }
      }
      return { ok: false, error: `Unknown source ${target}` }
    }
    if (cmd === 'remove' || cmd === 'delete') {
      const idIdx = argv.indexOf('--id')
      const target = idIdx >= 0 ? argv[idIdx + 1] : (argv[1] ?? '')
      const idx = sources.findIndex(s => s.id === target || s.input === target || s.url === target)
      if (idx >= 0) sources.splice(idx, 1)
      return { ok: true, sources: [...sources] }
    }
    return { ok: true, sources: [...sources] }
  }

  return { sources, log }
}

describe('UX-C First run (Onboarding): multi-link business context add, remove middle, and re-read', () => {
  it('adds 4 links, removes the 2nd link in the middle, re-reads the 3rd link, and touches only the right link each time', async () => {
    let bc!: ReturnType<typeof installMultiLinkBusinessContext>
    const { user } = await open(
      { accounts: [], desk: null, remote: null, llm: 'publik', setup: { has_gemini_key: true, onboarded: false } },
      f => {
        installStatefulUxBridge(f)
        bc = installMultiLinkBusinessContext(f)
      }
    )

    const links = [
      'https://alpha.example',
      'https://beta-middle.example',
      'https://gamma-reread.example',
      'https://delta-last.example'
    ]

    const input = screen.getByPlaceholderText(/your website or @handle/i) as HTMLInputElement
    for (const url of links) {
      fireEvent.change(input, { target: { value: url } })
      await user.click(screen.getByRole('button', { name: /^read$/i }))
      await settle()
    }

    // All 4 links must appear on Onboarding
    for (const url of links) {
      expect(text(document.body)).toContain(url)
    }
    expect(bc.sources.map(s => s.input)).toEqual(links)

    // Remove the 2nd link (in the middle: https://beta-middle.example, id bc_2)
    const middleText = screen.getByText('https://beta-middle.example')
    const middleRow = middleText.closest('li, article, tr') ?? middleText.parentElement!.parentElement!
    const removeBtn = within(middleRow).getByRole('button', { name: /remove|delete|×|x/i })
    await user.click(removeBtn)
    await settle()

    const removeCalls = bc.log.filter(x => x.argv[0] === 'remove' || x.argv[0] === 'delete')
    expect(removeCalls).toHaveLength(1)
    expect(removeCalls[0].argv).toContain('bc_2')

    // 2nd link is gone; 1st, 3rd, and 4th remain intact
    expect(bc.sources.map(s => s.input)).toEqual([
      'https://alpha.example',
      'https://gamma-reread.example',
      'https://delta-last.example'
    ])
    expect(text(document.body)).not.toContain('https://beta-middle.example')
    expect(text(document.body)).toContain('https://alpha.example')
    expect(text(document.body)).toContain('https://gamma-reread.example')
    expect(text(document.body)).toContain('https://delta-last.example')

    // Read the 3rd link (https://gamma-reread.example, id bc_3) again
    const gammaText = screen.getByText('https://gamma-reread.example')
    const gammaRow = gammaText.closest('li, article, tr') ?? gammaText.parentElement!.parentElement!
    const rereadBtn = within(gammaRow).getByRole('button', { name: /re-?read|refresh|read again/i })
    await user.click(rereadBtn)
    await settle()

    const refreshCalls = bc.log.filter(x => x.argv[0] === 'refresh')
    expect(refreshCalls).toHaveLength(1)
    expect(refreshCalls[0].argv).toContain('--id')
    expect(refreshCalls[0].argv).toContain('bc_3')
    expect(refreshCalls[0].argv).not.toContain('bc_1')
    expect(refreshCalls[0].argv).not.toContain('bc_4')

    // Surviving list still has exact 3 links (no duplicate, 1st and 4th untouched)
    expect(bc.sources.map(s => s.input)).toEqual([
      'https://alpha.example',
      'https://gamma-reread.example',
      'https://delta-last.example'
    ])
    expect(bc.sources.find(s => s.input === 'https://gamma-reread.example')?.summary).toBe(
      'Re-read summary for https://gamma-reread.example'
    )
    expect(bc.sources.find(s => s.input === 'https://alpha.example')?.summary).toBe('Summary 1 for https://alpha.example')
    expect(bc.sources.find(s => s.input === 'https://delta-last.example')?.summary).toBe(
      'Summary 4 for https://delta-last.example'
    )

    // Continue -> Home -> Studio -> Home preserves the exact 3 surviving links
    await user.click(screen.getByRole('button', { name: /^continue$/i }))
    await settle()
    await user.click(tab('Studio'))
    await settle()
    await user.click(tab('Home'))
    await settle()

    expect(text(document.body)).toContain('https://alpha.example')
    expect(text(document.body)).not.toContain('https://beta-middle.example')
    expect(text(document.body)).toContain('https://gamma-reread.example')
    expect(text(document.body)).toContain('https://delta-last.example')
  })
})
