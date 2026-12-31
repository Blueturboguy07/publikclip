// @vitest-environment jsdom
// Settings recovery and tab-switch tests across EVERY Settings tab:
// 1. Change something -> refused save -> another save that works: message, shown values, and stored values agree after EACH step.
// 2. Leaving a tab with unsaved changes and coming back does not accidentally save, and closing + reopening restores stored values cleanly.
import { cleanup, fireEvent, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  StatefulLimits,
  dialog,
  header,
  home,
  installStatefulUxBridge,
  settle,
  text,
  withAccounts
} from './ux-c-kit'

afterEach(cleanup)

async function openTab(user: any, tabName: string) {
  await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
  await settle()
  const d = dialog()!
  await user.click(within(d).getByRole('tab', { name: new RegExp(tabName, 'i') }))
  await settle()
  return d
}

function readLimits(d: HTMLElement): StatefulLimits {
  return {
    posting_start_hour: Number((within(d).getByLabelText(/posting starts/i) as HTMLInputElement).value),
    posting_end_hour: Number((within(d).getByLabelText(/posting ends/i) as HTMLInputElement).value),
    paid_per_day: Number((within(d).getByLabelText(/paid clips per day/i) as HTMLInputElement).value),
    min_gap_minutes: Number((within(d).getByLabelText(/minimum gap/i) as HTMLInputElement).value),
    disk_cap_gb: Number((within(d).getByLabelText(/disk cap/i) as HTMLInputElement).value),
    hold_new_clips: (within(d).getByLabelText(/hold new clips/i) as HTMLInputElement).checked
  }
}

function readAppealMode(d: HTMLElement): 'ask' | 'auto' | 'off' {
  for (const [m, lbl] of [
    ['ask', 'Ask before sending'],
    ['auto', 'Auto-send strong'],
    ['off', 'Off']
  ] as const) {
    const b = within(d).getByRole('button', { name: lbl })
    if (b.getAttribute('aria-pressed') === 'true' || /active|main|on|selected/i.test(b.className)) return m
  }
  throw new Error(`No active appeal mode in ${text(d)}`)
}

function readEngine(d: HTMLElement): 'publik' | 'claude' | 'gemini' | 'ollama' {
  for (const [e, lbl] of [
    ['publik', 'Publik API'],
    ['claude', 'Claude Code'],
    ['gemini', 'Gemini key'],
    ['ollama', 'Local Ollama']
  ] as const) {
    const b = within(d).getByRole('button', { name: lbl })
    if (
      b.getAttribute('aria-pressed') === 'true' ||
      b.getAttribute('aria-checked') === 'true' ||
      /main|active|on|sel/i.test(b.className)
    ) {
      return e
    }
  }
  throw new Error(`No active engine in ${text(d)}`)
}

describe('UX-C Settings: refused save followed by accepted save on EVERY tab', () => {
  it('Bot and limits: refused save shows error and keeps stored values; subsequent accepted save clears error and matches shown + stored values', async () => {
    let store!: ReturnType<typeof installStatefulUxBridge>
    let attempt = 0
    const { user } = await home({}, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_sr_lim', state: 'connected', posting: false }])(f)
      store = installStatefulUxBridge(f, { limits: { paid_per_day: 3, disk_cap_gb: 20, hold_new_clips: false } })
      const realSet = f.answers['limits-set']
      f.answers['limits-set'] = (fl: Record<string, string>) => {
        attempt += 1
        if (attempt === 1) return { ok: false, error: 'Limits disk is full' }
        return realSet(fl)
      }
    })

    const d = await openTab(user, 'Bot and limits')

    // Step 1: refused save
    fireEvent.change(within(d).getByLabelText(/paid clips per day/i), { target: { value: '8' } })
    await user.click(within(d).getByLabelText(/hold new clips/i))
    await user.click(within(d).getByRole('button', { name: /save limits/i }))
    await settle()

    expect(text(d)).toContain('Limits disk is full')
    expect(text(d)).not.toContain('Limits saved.')
    expect(store.limits.paid_per_day).toBe(3)
    expect(store.limits.hold_new_clips).toBe(false)

    // Step 2: change again and succeed
    fireEvent.change(within(d).getByLabelText(/paid clips per day/i), { target: { value: '6' } })
    fireEvent.change(within(d).getByLabelText(/disk cap/i), { target: { value: '85' } })
    await user.click(within(d).getByRole('button', { name: /save limits/i }))
    await settle()

    expect(text(d)).not.toContain('Limits disk is full')
    expect(text(d)).toContain('Limits saved.')
    expect(store.limits.paid_per_day).toBe(6)
    expect(store.limits.disk_cap_gb).toBe(85)
    expect(store.limits.hold_new_clips).toBe(true)
    expect(readLimits(d)).toEqual(store.limits)

    // Reopen confirms stored == shown
    await user.keyboard('{Escape}')
    await settle()
    const d2 = await openTab(user, 'Bot and limits')
    expect(readLimits(d2)).toEqual(store.limits)
  })

  it('Appeals: refused save shows error and keeps stored values; subsequent accepted save clears error and matches shown + stored values', async () => {
    let store!: ReturnType<typeof installStatefulUxBridge>
    let attempt = 0
    const { user } = await home({}, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_sr_ap', state: 'connected', posting: false }])(f)
      store = installStatefulUxBridge(f, { appeals: { mode: 'ask', about: 'Original note' } })
      const realSet = f.answers['appeals-settings-set']
      f.answers['appeals-settings-set'] = (fl: Record<string, string>) => {
        attempt += 1
        if (attempt === 1) return { ok: false, error: 'Appeals store is locked' }
        return realSet(fl)
      }
    })

    const d = await openTab(user, 'Appeals')

    // Step 1: refused save
    await user.click(within(d).getByRole('button', { name: 'Auto-send strong' }))
    fireEvent.change(within(d).getByLabelText(/how you edit/i), { target: { value: 'First attempt note' } })
    await user.click(within(d).getByRole('button', { name: /save appeal settings/i }))
    await settle()

    expect(text(d)).toContain('Appeals store is locked')
    expect(text(d)).not.toMatch(/saved\./i)
    expect(store.appeals).toEqual({ mode: 'ask', about: 'Original note' })

    // Step 2: accepted save
    await user.click(within(d).getByRole('button', { name: 'Off' }))
    fireEvent.change(within(d).getByLabelText(/how you edit/i), { target: { value: 'Recovered note' } })
    await user.click(within(d).getByRole('button', { name: /save appeal settings/i }))
    await settle()

    expect(text(d)).not.toContain('Appeals store is locked')
    expect(text(d)).toMatch(/saved\./i)
    expect(store.appeals).toEqual({ mode: 'off', about: 'Recovered note' })
    expect(readAppealMode(d)).toBe('off')
    expect((within(d).getByLabelText(/how you edit/i) as HTMLTextAreaElement).value).toBe('Recovered note')

    await user.keyboard('{Escape}')
    await settle()
    const d2 = await openTab(user, 'Appeals')
    expect(readAppealMode(d2)).toBe('off')
    expect((within(d2).getByLabelText(/how you edit/i) as HTMLTextAreaElement).value).toBe('Recovered note')
  })

  it('AI and keys: refused engine switch shows error and keeps stored engine; subsequent accepted switch clears error and persists', async () => {
    let attempt = 0
    const { fake, user } = await home({ llm: 'publik' }, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_sr_ai', state: 'connected', posting: false }])(f)
      installStatefulUxBridge(f)
      f.answers['set-llm'] = (fl: Record<string, string>) => {
        attempt += 1
        if (attempt === 1) return { ok: false, error: 'Ollama service is offline' }
        f.state.llm = fl.engine
        return { ok: true, engine: fl.engine }
      }
    })

    const d = await openTab(user, 'AI and keys')

    // Step 1: refused switch to ollama
    await user.click(within(d).getByRole('button', { name: 'Local Ollama' }))
    await settle()
    expect(text(d)).toContain('Ollama service is offline')
    expect(fake.state.llm).toBe('publik')
    expect(readEngine(d)).toBe('publik')

    // Step 2: accepted switch to claude
    await user.click(within(d).getByRole('button', { name: 'Claude Code' }))
    await settle()
    expect(text(d)).not.toContain('Ollama service is offline')
    expect(fake.state.llm).toBe('claude')
    expect(readEngine(d)).toBe('claude')

    await user.keyboard('{Escape}')
    await settle()
    const d2 = await openTab(user, 'AI and keys')
    expect(readEngine(d2)).toBe('claude')
  })

  it('Data and updates: refused clean-run shows error and keeps recoverable files; subsequent accepted clean-run clears error and frees files', async () => {
    let store!: ReturnType<typeof installStatefulUxBridge>
    let attempt = 0
    const { user } = await home({}, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_sr_data', state: 'connected', posting: false }])(f)
      store = installStatefulUxBridge(f, { clean: { file_count: 14, freed_bytes: 524_288_000 } })
      const realRun = f.answers['clean-run']
      f.answers['clean-run'] = () => {
        attempt += 1
        if (attempt === 1) return { ok: false, error: 'Render file is locked' }
        return realRun()
      }
    })

    const d = await openTab(user, 'Data and updates')

    // Step 1: refused clean-run
    await user.click(within(d).getByRole('button', { name: /free up 500 mb/i }))
    await settle()
    expect(text(d)).toContain('Render file is locked')
    expect(store.clean.file_count).toBe(14)

    // Step 2: accepted clean-run
    await user.click(within(d).getByRole('button', { name: /free up 500 mb/i }))
    await settle()
    expect(text(d)).not.toContain('Render file is locked')
    expect(store.clean.file_count).toBe(0)
    expect(store.clean.freed_bytes).toBe(0)
  })
})

describe('UX-C Settings: leaving a tab with unsaved changes and coming back', () => {
  it('leaving Bot and limits and Appeals with unsaved changes never saves silently, and returning + reopening agree with stored values', async () => {
    let store!: ReturnType<typeof installStatefulUxBridge>
    const { fake, user } = await home({}, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_unsaved', state: 'connected', posting: false }])(f)
      store = installStatefulUxBridge(f, {
        limits: { paid_per_day: 4, disk_cap_gb: 30, hold_new_clips: false },
        appeals: { mode: 'ask', about: 'Stored appeal note' }
      })
    })

    const d = await openTab(user, 'Bot and limits')
    fireEvent.change(within(d).getByLabelText(/paid clips per day/i), { target: { value: '9' } })
    fireEvent.change(within(d).getByLabelText(/disk cap/i), { target: { value: '300' } })
    await user.click(within(d).getByLabelText(/hold new clips/i))

    // Leave Bot and limits for Appeals without clicking Save
    await user.click(within(d).getByRole('tab', { name: /appeals/i }))
    await settle()
    expect(fake.of('limits-set')).toHaveLength(0)
    expect(store.limits).toMatchObject({ paid_per_day: 4, disk_cap_gb: 30, hold_new_clips: false })

    // Edit Appeals without clicking Save, then go back to Bot and limits
    await user.click(within(d).getByRole('button', { name: 'Off' }))
    fireEvent.change(within(d).getByLabelText(/how you edit/i), { target: { value: 'Unsaved appeal edit' } })
    await user.click(within(d).getByRole('tab', { name: /bot and limits/i }))
    await settle()

    expect(fake.of('appeals-settings-set')).toHaveLength(0)
    expect(store.appeals).toEqual({ mode: 'ask', about: 'Stored appeal note' })

    // Returning to Bot and limits shows stored values (4, 30, false) cleanly, not stale half-saved state
    expect(readLimits(d)).toMatchObject({ paid_per_day: 4, disk_cap_gb: 30, hold_new_clips: false })

    // Returning to Appeals shows stored values cleanly
    await user.click(within(d).getByRole('tab', { name: /appeals/i }))
    await settle()
    expect(readAppealMode(d)).toBe('ask')
    expect((within(d).getByLabelText(/how you edit/i) as HTMLTextAreaElement).value).toBe('Stored appeal note')

    // Close and reopen Settings -> stored values still intact
    await user.keyboard('{Escape}')
    await settle()
    const d2 = await openTab(user, 'Bot and limits')
    expect(readLimits(d2)).toMatchObject({ paid_per_day: 4, disk_cap_gb: 30, hold_new_clips: false })
  })
})
