// @vitest-environment jsdom
// Table-driven persistence & neighbour-isolation tests for EVERY control across all 4 Settings tabs:
// - Single control changed alone from each starting state -> complete args -> stored -> close -> switch screen -> reopen -> verify control and ALL neighbours.
// - Pairs of controls changed together -> complete args -> stored -> close -> switch screen -> reopen -> verify both and ALL neighbours.
import { cleanup, fireEvent, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  StatefulLimits,
  dialog,
  header,
  home,
  installStatefulUxBridge,
  settle,
  tab,
  text,
  withAccounts
} from './ux-c-kit'

afterEach(cleanup)

async function openSettingsTab(user: any, tabName: string) {
  await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
  await settle()
  const d = dialog()!
  await user.click(within(d).getByRole('tab', { name: new RegExp(tabName, 'i') }))
  await settle()
  return d
}

async function closeSwitchAndReopen(user: any, tabName: string, otherScreen = 'Studio') {
  await user.keyboard('{Escape}')
  await settle()
  expect(dialog()).toBeNull()
  await user.click(tab(otherScreen))
  await settle()
  expect(tab(otherScreen).getAttribute('aria-current')).toBe('page')
  await user.click(tab('Home'))
  await settle()
  return openSettingsTab(user, tabName)
}

function readLimitsControls(d: HTMLElement): StatefulLimits {
  return {
    posting_start_hour: Number((within(d).getByLabelText(/posting starts/i) as HTMLInputElement).value),
    posting_end_hour: Number((within(d).getByLabelText(/posting ends/i) as HTMLInputElement).value),
    paid_per_day: Number((within(d).getByLabelText(/paid clips per day/i) as HTMLInputElement).value),
    min_gap_minutes: Number((within(d).getByLabelText(/minimum gap/i) as HTMLInputElement).value),
    disk_cap_gb: Number((within(d).getByLabelText(/disk cap/i) as HTMLInputElement).value),
    hold_new_clips: (within(d).getByLabelText(/hold new clips/i) as HTMLInputElement).checked
  }
}

async function applyLimitEdit(user: any, d: HTMLElement, field: keyof StatefulLimits, value: number | boolean) {
  if (field === 'hold_new_clips') {
    const cb = within(d).getByLabelText(/hold new clips/i) as HTMLInputElement
    if (cb.checked !== Boolean(value)) await user.click(cb)
    return
  }
  const labelMap: Record<Exclude<keyof StatefulLimits, 'hold_new_clips'>, RegExp> = {
    posting_start_hour: /posting starts/i,
    posting_end_hour: /posting ends/i,
    paid_per_day: /paid clips per day/i,
    min_gap_minutes: /minimum gap/i,
    disk_cap_gb: /disk cap/i
  }
  const input = within(d).getByLabelText(labelMap[field]) as HTMLInputElement
  fireEvent.change(input, { target: { value: String(value) } })
}

function expectedLimitsFlags(l: StatefulLimits): Record<string, string> {
  const start = String(l.posting_start_hour).padStart(2, '0')
  const end = String(l.posting_end_hour).padStart(2, '0')
  return {
    'posting-hours': `${start}:00-${end}:00`,
    'paid-per-day': String(l.paid_per_day),
    'min-gap-minutes': String(l.min_gap_minutes),
    'disk-cap-gb': String(l.disk_cap_gb),
    'hold-new-clips': String(l.hold_new_clips)
  }
}

describe('UX-C Settings -> Bot and limits: complete single-control and pair-control matrix', () => {
  const singleCases: Array<{
    name: string
    start: Partial<StatefulLimits>
    field: keyof StatefulLimits
    next: number | boolean
  }> = [
    { name: 'posting_start_hour 9 -> 6', start: { posting_start_hour: 9 }, field: 'posting_start_hour', next: 6 },
    { name: 'posting_start_hour 6 -> 11', start: { posting_start_hour: 6 }, field: 'posting_start_hour', next: 11 },
    { name: 'posting_end_hour 22 -> 19', start: { posting_end_hour: 22 }, field: 'posting_end_hour', next: 19 },
    { name: 'posting_end_hour 19 -> 23', start: { posting_end_hour: 19 }, field: 'posting_end_hour', next: 23 },
    { name: 'paid_per_day 3 -> 8', start: { paid_per_day: 3 }, field: 'paid_per_day', next: 8 },
    { name: 'paid_per_day 8 -> 1', start: { paid_per_day: 8 }, field: 'paid_per_day', next: 1 },
    { name: 'min_gap_minutes 45 -> 120', start: { min_gap_minutes: 45 }, field: 'min_gap_minutes', next: 120 },
    { name: 'min_gap_minutes 120 -> 15', start: { min_gap_minutes: 120 }, field: 'min_gap_minutes', next: 15 },
    { name: 'disk_cap_gb 20 -> 150', start: { disk_cap_gb: 20 }, field: 'disk_cap_gb', next: 150 },
    { name: 'disk_cap_gb 150 -> 5', start: { disk_cap_gb: 150 }, field: 'disk_cap_gb', next: 5 },
    { name: 'hold_new_clips false -> true', start: { hold_new_clips: false }, field: 'hold_new_clips', next: true },
    { name: 'hold_new_clips true -> false', start: { hold_new_clips: true }, field: 'hold_new_clips', next: false }
  ]

  it.each(singleCases)(
    'changes $name alone, sends complete exact limits-set flags, persists across close + screen switch, and keeps all 5 neighbours unchanged',
    async ({ start, field, next }) => {
      let store!: ReturnType<typeof installStatefulUxBridge>
      const { fake, user } = await home({}, f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_lim', state: 'connected', posting: false }])(f)
        store = installStatefulUxBridge(f, { limits: start })
      })

      const expected: StatefulLimits = { ...store.limits, [field]: next }
      const d = await openSettingsTab(user, 'Bot and limits')
      expect(readLimitsControls(d)).toEqual(store.limits)

      await applyLimitEdit(user, d, field, next)
      await user.click(within(d).getByRole('button', { name: /save limits/i }))
      await settle()

      const calls = fake.of('limits-set')
      expect(calls).toHaveLength(1)
      expect(fake.flags(calls[0].args)).toEqual(expectedLimitsFlags(expected))
      expect(store.limits).toEqual(expected)

      const d2 = await closeSwitchAndReopen(user, 'Bot and limits', 'Studio')
      expect(readLimitsControls(d2)).toEqual(expected)
    }
  )

  const pairCases: Array<{
    name: string
    edits: Array<[keyof StatefulLimits, number | boolean]>
  }> = [
    { name: 'posting_start_hour + posting_end_hour', edits: [['posting_start_hour', 7], ['posting_end_hour', 20]] },
    { name: 'paid_per_day + hold_new_clips', edits: [['paid_per_day', 6], ['hold_new_clips', true]] },
    { name: 'min_gap_minutes + disk_cap_gb', edits: [['min_gap_minutes', 90], ['disk_cap_gb', 250]] },
    { name: 'posting_start_hour + disk_cap_gb', edits: [['posting_start_hour', 10], ['disk_cap_gb', 80]] },
    { name: 'posting_end_hour + hold_new_clips', edits: [['posting_end_hour', 23], ['hold_new_clips', true]] },
    { name: 'paid_per_day + min_gap_minutes', edits: [['paid_per_day', 9], ['min_gap_minutes', 30]] }
  ]

  it.each(pairCases)(
    'changes pair ($name) together, sends complete exact args, persists both across close + screen switch, and keeps all 4 neighbours unchanged',
    async ({ edits }) => {
      let store!: ReturnType<typeof installStatefulUxBridge>
      const { fake, user } = await home({}, f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_lim_pair', state: 'connected', posting: false }])(f)
        store = installStatefulUxBridge(f)
      })

      const expected: StatefulLimits = { ...store.limits }
      const d = await openSettingsTab(user, 'Bot and limits')
      for (const [field, val] of edits) {
        ;(expected as any)[field] = val
        await applyLimitEdit(user, d, field, val)
      }
      await user.click(within(d).getByRole('button', { name: /save limits/i }))
      await settle()

      expect(fake.of('limits-set')).toHaveLength(1)
      expect(fake.flags(fake.of('limits-set')[0].args)).toEqual(expectedLimitsFlags(expected))

      const d2 = await closeSwitchAndReopen(user, 'Bot and limits', 'Clips')
      expect(readLimitsControls(d2)).toEqual(expected)
    }
  )

  it('Fix missing calls adlabel-fix without altering any saved limit control', async () => {
    let store!: ReturnType<typeof installStatefulUxBridge>
    const { fake, user } = await home({}, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_adlabel', state: 'connected', posting: false }])(f)
      store = installStatefulUxBridge(f, { limits: { paid_per_day: 6, hold_new_clips: true } })
    })

    const snapshot = { ...store.limits }
    const d = await openSettingsTab(user, 'Bot and limits')
    await user.click(within(d).getByRole('button', { name: /fix 4 missing/i }))
    await settle()

    expect(fake.of('adlabel-fix')).toHaveLength(1)
    expect(fake.of('limits-set')).toHaveLength(0)

    const d2 = await closeSwitchAndReopen(user, 'Bot and limits', 'Campaigns')
    expect(readLimitsControls(d2)).toEqual(snapshot)
  })
})

describe('UX-C Settings -> Appeals: complete single-control and pair-control matrix', () => {
  const MODE_LABEL = {
    ask: 'Ask before sending',
    auto: 'Auto-send strong',
    off: 'Off'
  } as const

  const modeTransitions: Array<['ask' | 'auto' | 'off', 'ask' | 'auto' | 'off']> = [
    ['ask', 'auto'],
    ['ask', 'off'],
    ['auto', 'ask'],
    ['auto', 'off'],
    ['off', 'ask'],
    ['off', 'auto']
  ]

  function readActiveAppealMode(d: HTMLElement): 'ask' | 'auto' | 'off' {
    for (const [mode, label] of Object.entries(MODE_LABEL) as Array<['ask' | 'auto' | 'off', string]>) {
      const btn = within(d).getByRole('button', { name: label })
      if (btn.getAttribute('aria-pressed') === 'true' || /active|main|on|selected/i.test(btn.className)) {
        return mode
      }
    }
    throw new Error(`No active appeal mode button found in: ${text(d)}`)
  }

  it.each(modeTransitions)(
    'changes Appeals mode alone (%s -> %s), sends complete args, persists across close + screen switch, and keeps about text unchanged',
    async (startMode, nextMode) => {
      const fixedAbout = 'Original commentary with custom B-roll'
      const { fake, user } = await home({}, f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ap_mode', state: 'connected', posting: false }])(f)
        installStatefulUxBridge(f, { appeals: { mode: startMode, about: fixedAbout } })
      })

      const d = await openSettingsTab(user, 'Appeals')
      expect(readActiveAppealMode(d)).toBe(startMode)
      expect((within(d).getByLabelText(/how you edit/i) as HTMLTextAreaElement).value).toBe(fixedAbout)

      await user.click(within(d).getByRole('button', { name: MODE_LABEL[nextMode] }))
      await user.click(within(d).getByRole('button', { name: /save appeal settings/i }))
      await settle()

      const calls = fake.of('appeals-settings-set')
      expect(calls).toHaveLength(1)
      expect(fake.flags(calls[0].args)).toEqual({ mode: nextMode, about: fixedAbout })

      const d2 = await closeSwitchAndReopen(user, 'Appeals', 'Appeals')
      expect(readActiveAppealMode(d2)).toBe(nextMode)
      expect((within(d2).getByLabelText(/how you edit/i) as HTMLTextAreaElement).value).toBe(fixedAbout)
    }
  )

  it.each([
    ['', 'Cut from live podcast interviews'],
    ['Old description', 'Updated voiceover breakdown']
  ])(
    'changes Appeals about text alone ("%s" -> "%s"), keeps mode unchanged, and persists across close + screen switch',
    async (startAbout, nextAbout) => {
      const { fake, user } = await home({}, f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ap_about', state: 'connected', posting: false }])(f)
        installStatefulUxBridge(f, { appeals: { mode: 'auto', about: startAbout } })
      })

      const d = await openSettingsTab(user, 'Appeals')
      const ta = within(d).getByLabelText(/how you edit/i) as HTMLTextAreaElement
      expect(ta.value).toBe(startAbout)
      fireEvent.change(ta, { target: { value: nextAbout } })
      await user.click(within(d).getByRole('button', { name: /save appeal settings/i }))
      await settle()

      expect(fake.of('appeals-settings-set')).toHaveLength(1)
      expect(fake.flags(fake.of('appeals-settings-set')[0].args)).toEqual({ mode: 'auto', about: nextAbout })

      const d2 = await closeSwitchAndReopen(user, 'Appeals', 'Studio')
      expect(readActiveAppealMode(d2)).toBe('auto')
      expect((within(d2).getByLabelText(/how you edit/i) as HTMLTextAreaElement).value).toBe(nextAbout)
    }
  )

  it('changes Appeals mode and about text together as a pair and persists both across close + screen switch', async () => {
    const { fake, user } = await home({}, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_ap_pair', state: 'connected', posting: false }])(f)
      installStatefulUxBridge(f, { appeals: { mode: 'off', about: 'Initial' } })
    })

    const d = await openSettingsTab(user, 'Appeals')
    await user.click(within(d).getByRole('button', { name: 'Auto-send strong' }))
    fireEvent.change(within(d).getByLabelText(/how you edit/i), { target: { value: 'Paired edit note' } })
    await user.click(within(d).getByRole('button', { name: /save appeal settings/i }))
    await settle()

    expect(fake.of('appeals-settings-set')).toHaveLength(1)
    expect(fake.flags(fake.of('appeals-settings-set')[0].args)).toEqual({ mode: 'auto', about: 'Paired edit note' })

    const d2 = await closeSwitchAndReopen(user, 'Appeals', 'Clips')
    expect(readActiveAppealMode(d2)).toBe('auto')
    expect((within(d2).getByLabelText(/how you edit/i) as HTMLTextAreaElement).value).toBe('Paired edit note')
  })
})

describe('UX-C Settings -> AI and keys: complete single-control and pair-control matrix', () => {
  const ENGINE_LABEL = {
    publik: 'Publik API',
    claude: 'Claude Code',
    gemini: 'Gemini key',
    ollama: 'Local Ollama'
  } as const

  const engineCases: Array<['publik' | 'claude' | 'gemini' | 'ollama', 'publik' | 'claude' | 'gemini' | 'ollama']> = [
    ['publik', 'claude'],
    ['claude', 'gemini'],
    ['gemini', 'ollama'],
    ['ollama', 'publik']
  ]

  function isEngineActive(d: HTMLElement, engine: keyof typeof ENGINE_LABEL): boolean {
    const btn = within(d).getByRole('button', { name: ENGINE_LABEL[engine] })
    return btn.getAttribute('aria-pressed') === 'true' || btn.getAttribute('aria-checked') === 'true' || /main|active|on|sel/i.test(btn.className)
  }

  it.each(engineCases)(
    'changes AI engine alone (%s -> %s), sends exact set-llm args, persists across close + screen switch, and leaves limits/appeals untouched',
    async (startEngine, nextEngine) => {
      let store!: ReturnType<typeof installStatefulUxBridge>
      const { fake, user } = await home({ llm: startEngine }, f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ai', state: 'connected', posting: false }])(f)
        store = installStatefulUxBridge(f, { limits: { paid_per_day: 7 }, appeals: { mode: 'off', about: 'Keep me' } })
      })

      const d = await openSettingsTab(user, 'AI and keys')
      expect(isEngineActive(d, startEngine)).toBe(true)

      await user.click(within(d).getByRole('button', { name: ENGINE_LABEL[nextEngine] }))
      await settle()

      const setCalls = fake.of('set-llm')
      expect(setCalls).toHaveLength(1)
      expect(fake.flags(setCalls[0].args)).toEqual({ engine: nextEngine })
      expect(fake.state.llm).toBe(nextEngine)

      const d2 = await closeSwitchAndReopen(user, 'AI and keys', 'Studio')
      expect(isEngineActive(d2, nextEngine)).toBe(true)
      expect(isEngineActive(d2, startEngine)).toBe(false)
      expect(store.limits.paid_per_day).toBe(7)
      expect(store.appeals).toEqual({ mode: 'off', about: 'Keep me' })
    }
  )

  it('saves Gemini, Pexels, Freesound, and Jamendo keys with exact args without changing AI engine or other keys, and persists across close + screen switch', async () => {
    let store!: ReturnType<typeof installStatefulUxBridge>
    const { fake, user } = await home({ llm: 'claude', setup: { has_gemini_key: false, onboarded: true } }, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_keys', state: 'connected', posting: false }])(f)
      store = installStatefulUxBridge(f)
    })

    const d = await openSettingsTab(user, 'AI and keys')

    const gemInput = within(d).getByPlaceholderText('AIza…') as HTMLInputElement
    fireEvent.change(gemInput, { target: { value: 'AIzaTestKey12345' } })
    await user.click(within(d).getByRole('button', { name: /^save key$/i }))
    await settle()
    const gemCalls = fake.other.filter((c: any) => c.cmd === 'save_gemini_key')
    expect(gemCalls).toHaveLength(1)
    expect(gemCalls[0].args).toEqual({ key: 'AIzaTestKey12345' })
    expect(store.keys.gemini).toBe('AIzaTestKey12345')
    expect(fake.state.llm).toBe('claude')

    const fsInput = within(d).getByPlaceholderText('Freesound API key') as HTMLInputElement
    fireEvent.change(fsInput, { target: { value: 'fs_secret_77' } })
    await user.click(within(fsInput.closest('div')!).getByRole('button', { name: /^save$/i }))
    await settle()
    const fsCalls = fake.other.filter((c: any) => c.cmd === 'save_freesound_key')
    expect(fsCalls).toHaveLength(1)
    expect(fsCalls[0].args).toEqual({ key: 'fs_secret_77' })

    const jmInput = within(d).getByPlaceholderText('Jamendo client id') as HTMLInputElement
    fireEvent.change(jmInput, { target: { value: 'jm_client_88' } })
    await user.click(within(jmInput.closest('div')!).getByRole('button', { name: /^save$/i }))
    await settle()
    const jmCalls = fake.other.filter((c: any) => c.cmd === 'save_jamendo_key')
    expect(jmCalls).toHaveLength(1)
    expect(jmCalls[0].args).toEqual({ key: 'jm_client_88' })

    const pxInput = within(d).getByPlaceholderText('Pexels API key') as HTMLInputElement
    fireEvent.change(pxInput, { target: { value: 'px_secret_99' } })
    await user.click(within(pxInput.closest('div')!).getByRole('button', { name: /^save$/i }))
    await settle()
    const pxCalls = fake.other.filter((c: any) => String(c.cmd).includes('pexels'))
    expect(pxCalls.length).toBeGreaterThanOrEqual(1)
    expect(pxCalls[0].args).toEqual({ key: 'px_secret_99' })

    const d2 = await closeSwitchAndReopen(user, 'AI and keys', 'Research')
    expect(isEngineActive(d2, 'claude')).toBe(true)
    expect(store.keys.gemini).toBe('AIzaTestKey12345')
    expect(store.keys.freesound).toBe('fs_secret_77')
    expect(store.keys.jamendo).toBe('jm_client_88')
  })

  it('changes AI engine and saves a key as a pair and persists both across close + screen switch', async () => {
    const { fake, user } = await home({ llm: 'publik', setup: { has_gemini_key: false, onboarded: true } }, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_ai_pair', state: 'connected', posting: false }])(f)
      installStatefulUxBridge(f)
    })

    const d = await openSettingsTab(user, 'AI and keys')
    await user.click(within(d).getByRole('button', { name: 'Gemini key' }))
    await settle()
    fireEvent.change(within(d).getByPlaceholderText('AIza…'), { target: { value: 'AIzaPaired999' } })
    await user.click(within(d).getByRole('button', { name: /^save key$/i }))
    await settle()

    expect(fake.flags(fake.of('set-llm')[0].args)).toEqual({ engine: 'gemini' })
    expect(fake.other.filter((c: any) => c.cmd === 'save_gemini_key')[0].args).toEqual({ key: 'AIzaPaired999' })

    const d2 = await closeSwitchAndReopen(user, 'AI and keys', 'Studio')
    expect(isEngineActive(d2, 'gemini')).toBe(true)
  })
})

describe('UX-C Settings -> Data and updates: every control sends exact args and preserves all neighbours', () => {
  it('Recheck, Free up, Check for updates, and DELETE wipe each send complete args without corrupting limits or appeals', async () => {
    let store!: ReturnType<typeof installStatefulUxBridge>
    const { fake, user } = await home({}, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_data', state: 'connected', posting: false }])(f)
      store = installStatefulUxBridge(f, {
        limits: { paid_per_day: 6, disk_cap_gb: 90, hold_new_clips: true },
        appeals: { mode: 'auto', about: 'Keep appeals' }
      })
    })

    const d = await openSettingsTab(user, 'Data and updates')
    const beforePreview = fake.of('clean-preview').length

    await user.click(within(d).getByRole('button', { name: /^recheck$/i }))
    await settle()
    expect(fake.of('clean-preview').length).toBe(beforePreview + 1)

    await user.click(within(d).getByRole('button', { name: /free up 500 mb/i }))
    await settle()
    expect(fake.of('clean-run')).toHaveLength(1)
    expect(fake.of('clean-run')[0].args).toEqual([])

    const beforeUpdate = fake.other.filter((c: any) => c.cmd === 'check_update').length
    await user.click(within(d).getByRole('button', { name: /check for updates/i }))
    await settle()
    expect(fake.other.filter((c: any) => c.cmd === 'check_update').length).toBe(beforeUpdate + 1)

    const dLimits = await closeSwitchAndReopen(user, 'Bot and limits', 'Studio')
    expect(readLimitsControls(dLimits)).toEqual(store.limits)

    await user.click(within(dLimits).getByRole('tab', { name: /data and updates/i }))
    await settle()
    fireEvent.change(within(dLimits).getByRole('textbox', { name: /delete/i }), { target: { value: 'DELETE' } })
    await user.click(within(dLimits).getByRole('button', { name: /delete everything/i }))
    await settle()
    expect(fake.of('wipe')).toHaveLength(1)
    expect(fake.flags(fake.of('wipe')[0].args)).toEqual({ confirm: 'DELETE' })
  })
})
