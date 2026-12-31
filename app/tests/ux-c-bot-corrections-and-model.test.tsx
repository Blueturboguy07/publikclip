// @vitest-environment jsdom
// 1. Bot corrections: bot accepts a save but answers with a DIFFERENT value -> screen shows the bot's value.
// 2. Partial refusal: bot refuses ONE of two changes -> screen is honest about BOTH.
// 3. Fixed-seed random-order state-machine model test across ALL controls (Settings limits, Appeals, AI engine, Account rows, closes, screen switches, reopenings).
import { cleanup, fireEvent, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  StatefulLimits,
  dialog,
  header,
  home,
  installStatefulUxBridge,
  press,
  rowOf,
  settle,
  tab,
  text,
  toggle,
  topDialog,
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

function readActiveAppealMode(d: HTMLElement): 'ask' | 'auto' | 'off' {
  const map: Array<['ask' | 'auto' | 'off', string]> = [
    ['ask', 'Ask before sending'],
    ['auto', 'Auto-send strong'],
    ['off', 'Off']
  ]
  for (const [mode, label] of map) {
    const btn = within(d).getByRole('button', { name: label })
    if (btn.getAttribute('aria-pressed') === 'true' || /active|main|on|selected/i.test(btn.className)) {
      return mode
    }
  }
  throw new Error(`No active appeal mode button found in: ${text(d)}`)
}

function readActiveEngine(d: HTMLElement): 'publik' | 'claude' | 'gemini' | 'ollama' {
  const map: Array<['publik' | 'claude' | 'gemini' | 'ollama', string]> = [
    ['publik', 'Publik API'],
    ['claude', 'Claude Code'],
    ['gemini', 'Gemini key'],
    ['ollama', 'Local Ollama']
  ]
  for (const [eng, label] of map) {
    const btn = within(d).getByRole('button', { name: label })
    if (
      btn.getAttribute('aria-pressed') === 'true' ||
      btn.getAttribute('aria-checked') === 'true' ||
      /main|active|on|sel/i.test(btn.className)
    ) {
      return eng
    }
  }
  throw new Error(`No active AI engine button found in: ${text(d)}`)
}

describe('UX-C Bot corrections: when the bot accepts but returns a different value, the screen shows the bot value', () => {
  it('Bot and limits: bot corrects saved numbers and hold_new_clips -> screen immediately shows bot values and keeps them after reopen', async () => {
    let store!: ReturnType<typeof installStatefulUxBridge>
    const { user } = await home({}, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_corr_lim', state: 'connected', posting: false }])(f)
      store = installStatefulUxBridge(f)
      const corrected: StatefulLimits = {
        posting_start_hour: 8,
        posting_end_hour: 20,
        paid_per_day: 5,
        min_gap_minutes: 60,
        disk_cap_gb: 100,
        hold_new_clips: true
      }
      f.answers['limits-set'] = () => {
        store.limits = { ...corrected }
        return {
          ok: true,
          posting_hours: '08:00-20:00',
          ...corrected,
          ranges: store.ranges,
          limits: { ...corrected, ranges: store.ranges }
        }
      }
    })

    const d = await openSettingsTab(user, 'Bot and limits')
    fireEvent.change(within(d).getByLabelText(/posting starts/i), { target: { value: '7' } })
    fireEvent.change(within(d).getByLabelText(/posting ends/i), { target: { value: '21' } })
    fireEvent.change(within(d).getByLabelText(/paid clips per day/i), { target: { value: '9' } })
    fireEvent.change(within(d).getByLabelText(/minimum gap/i), { target: { value: '20' } })
    fireEvent.change(within(d).getByLabelText(/disk cap/i), { target: { value: '300' } })
    await user.click(within(d).getByRole('button', { name: /save limits/i }))
    await settle()

    expect(readLimitsControls(d)).toEqual({
      posting_start_hour: 8,
      posting_end_hour: 20,
      paid_per_day: 5,
      min_gap_minutes: 60,
      disk_cap_gb: 100,
      hold_new_clips: true
    })

    await user.keyboard('{Escape}')
    await settle()
    await user.click(tab('Studio'))
    await settle()
    await user.click(tab('Home'))
    await settle()
    const d2 = await openSettingsTab(user, 'Bot and limits')
    expect(readLimitsControls(d2)).toEqual({
      posting_start_hour: 8,
      posting_end_hour: 20,
      paid_per_day: 5,
      min_gap_minutes: 60,
      disk_cap_gb: 100,
      hold_new_clips: true
    })
  })

  it('Appeals: bot accepts save but answers with corrected mode and trimmed/normalized about text -> screen shows bot values', async () => {
    let store!: ReturnType<typeof installStatefulUxBridge>
    const { user } = await home({}, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_corr_ap', state: 'connected', posting: false }])(f)
      store = installStatefulUxBridge(f, { appeals: { mode: 'off', about: '' } })
      f.answers['appeals-settings-set'] = () => {
        store.appeals = { mode: 'ask', about: 'Normalized by bot' }
        return {
          ok: true,
          settings: { mode: 'ask', about: 'Normalized by bot' }
        }
      }
    })

    const d = await openSettingsTab(user, 'Appeals')
    await user.click(within(d).getByRole('button', { name: 'Auto-send strong' }))
    fireEvent.change(within(d).getByLabelText(/how you edit/i), { target: { value: '  Raw user note  ' } })
    await user.click(within(d).getByRole('button', { name: /save appeal settings/i }))
    await settle()

    expect(readActiveAppealMode(d)).toBe('ask')
    expect((within(d).getByLabelText(/how you edit/i) as HTMLTextAreaElement).value).toBe('Normalized by bot')
  })

  it('AI engine: bot accepts set-llm but answers with a different engine -> screen shows the engine returned by the bot', async () => {
    const { user } = await home({ llm: 'publik' }, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_corr_ai', state: 'connected', posting: false }])(f)
      installStatefulUxBridge(f)
      f.answers['set-llm'] = () => {
        f.state.llm = 'claude'
        return { ok: true, engine: 'claude' }
      }
    })

    const d = await openSettingsTab(user, 'AI and keys')
    await user.click(within(d).getByRole('button', { name: 'Local Ollama' }))
    await settle()

    expect(readActiveEngine(d)).toBe('claude')
  })

  it('Account row Posting switch: bot accepts account-set but status reads back posting=false -> switch stays Off', async () => {
    const { user } = await home({}, f => {
      withAccounts([{ id: 'acc_corr', platform: 'youtube', handle: 'zz_corr_acc', state: 'connected', posting: false }])(f)
      installStatefulUxBridge(f)
      f.answers['account-set'] = () => {
        return { ok: true, account: { ...f.state.accounts[0], posting: false } }
      }
    })

    await user.click(toggle(rowOf('acc_corr')!))
    await settle()
    const d = topDialog()
    if (d && /turn posting on/i.test(text(d))) await press(user, /turn posting on/i, d)

    expect(toggle(rowOf('acc_corr')!).getAttribute('aria-checked')).toBe('false')
  })

  it('Posting ends (hour): entering 24 (within advertised Range 1-24) must either send 24:00 or show a range error, never silently send 23:00', async () => {
    const { fake, user } = await home({}, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_end24', state: 'connected', posting: false }])(f)
      installStatefulUxBridge(f, { limits: { posting_start_hour: 9, posting_end_hour: 19 } })
    })

    const d = await openSettingsTab(user, 'Bot and limits')
    fireEvent.change(within(d).getByLabelText(/posting ends/i), { target: { value: '24' } })
    await user.click(within(d).getByRole('button', { name: /save limits/i }))
    await settle()

    const calls = fake.of('limits-set')
    if (calls.length > 0) {
      // If it sent limits-set, it must send what the user asked for (24:00), never silently alter it to 23:00
      expect(fake.flags(calls[0].args)['posting-hours']).toBe('09:00-24:00')
    } else {
      // Or if 24 is disallowed, it must show an honest range error
      expect(text(d)).toMatch(/range|between|0|23|valid/i)
    }
  })
})

describe('UX-C Partial refusal: when the bot refuses one of two changes, the screen is honest about both', () => {
  it('PostingConfirmDialog (2 accounts checked): account 1 succeeds, account 2 refused -> honest error shown, account 1 On, account 2 Off', async () => {
    const { user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts([
          { id: 'acc_ok', platform: 'youtube', handle: 'zz_part_ok', state: 'connected', posting: false },
          { id: 'acc_bad', platform: 'instagram', handle: 'zz_part_bad', state: 'connected', posting: false }
        ])(f)
        installStatefulUxBridge(f)
        f.answers['account-set'] = (fl: Record<string, string>) => {
          if (fl.id === 'acc_bad') {
            return { ok: false, error: 'Account zz_part_bad needs verification' }
          }
          const a = f.state.accounts.find((x: any) => x.id === fl.id)
          if (a && fl.posting !== undefined) a.posting = fl.posting === 'true'
          return { ok: true, account: a }
        }
      }
    )

    await user.click(within(header()!).getByRole('button', { name: 'Start posting bot' }))
    await settle()
    await press(user, /turn posting on & start/i, topDialog()!)

    expect(text(document.body)).toMatch(/needs verification|could not|failed/i)

    if (topDialog()) {
      await user.keyboard('{Escape}')
      await settle()
    }
    expect(toggle(rowOf('acc_ok')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_bad')!).getAttribute('aria-checked')).toBe('false')
  })

  it('Two account rows toggled in sequence: row 1 succeeds, row 2 refused -> row 1 stays On, row 2 stays Off with visible error', async () => {
    const { user } = await home({}, f => {
      withAccounts([
        { id: 'acc_r1', platform: 'youtube', handle: 'zz_r1_ok', state: 'connected', posting: false },
        { id: 'acc_r2', platform: 'instagram', handle: 'zz_r2_bad', state: 'connected', posting: false }
      ])(f)
      installStatefulUxBridge(f)
      f.answers['account-set'] = (fl: Record<string, string>) => {
        if (fl.id === 'acc_r2') {
          return { ok: false, error: 'Posting limit locked for zz_r2_bad' }
        }
        const a = f.state.accounts.find((x: any) => x.id === fl.id)
        if (a && fl.posting !== undefined) a.posting = fl.posting === 'true'
        return { ok: true, account: a }
      }
    })

    await user.click(toggle(rowOf('acc_r1')!))
    await settle()
    let d = topDialog()
    if (d && /turn posting on/i.test(text(d))) await press(user, /turn posting on/i, d)

    await user.click(toggle(rowOf('acc_r2')!))
    await settle()
    d = topDialog()
    if (d && /turn posting on/i.test(text(d))) await press(user, /turn posting on/i, d)

    expect(toggle(rowOf('acc_r1')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_r2')!).getAttribute('aria-checked')).toBe('false')
    expect(text(document.body)).toContain('Posting limit locked for zz_r2_bad')
  })

  it('Two Settings saves in one session: Bot and limits succeeds, Appeals refused -> honest error on Appeals while Limits stays persisted', async () => {
    let store!: ReturnType<typeof installStatefulUxBridge>
    const { user } = await home({}, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_two_tabs', state: 'connected', posting: false }])(f)
      store = installStatefulUxBridge(f, {
        limits: { paid_per_day: 3 },
        appeals: { mode: 'ask', about: 'Original note' }
      })
      f.answers['appeals-settings-set'] = () => ({
        ok: false,
        error: 'Appeals config is read-only'
      })
    })

    const d = await openSettingsTab(user, 'Bot and limits')
    fireEvent.change(within(d).getByLabelText(/paid clips per day/i), { target: { value: '6' } })
    await user.click(within(d).getByRole('button', { name: /save limits/i }))
    await settle()
    expect(store.limits.paid_per_day).toBe(6)

    await user.click(within(d).getByRole('tab', { name: /appeals/i }))
    await settle()
    await user.click(within(d).getByRole('button', { name: 'Auto-send strong' }))
    fireEvent.change(within(d).getByLabelText(/how you edit/i), { target: { value: 'Should not save' } })
    await user.click(within(d).getByRole('button', { name: /save appeal settings/i }))
    await settle()

    expect(text(d)).toContain('Appeals config is read-only')
    expect(text(d)).not.toMatch(/saved\./i)

    await user.keyboard('{Escape}')
    await settle()
    await user.click(tab('Studio'))
    await settle()
    await user.click(tab('Home'))
    await settle()

    const dLim = await openSettingsTab(user, 'Bot and limits')
    expect(readLimitsControls(dLim).paid_per_day).toBe(6)

    await user.click(within(dLim).getByRole('tab', { name: /appeals/i }))
    await settle()
    expect(readActiveAppealMode(dLim)).toBe('ask')
    expect((within(dLim).getByLabelText(/how you edit/i) as HTMLTextAreaElement).value).toBe('Original note')
  })

  it('Refused limits-set on a pair of edited fields shows error, never claims saved, and restores prior values on reopen', async () => {
    const { user } = await home({}, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_lim_refuse', state: 'connected', posting: false }])(f)
      installStatefulUxBridge(f, { limits: { paid_per_day: 4, hold_new_clips: false } })
      f.answers['limits-set'] = () => ({ ok: false, error: 'Limits file is read-only' })
    })

    const d = await openSettingsTab(user, 'Bot and limits')
    fireEvent.change(within(d).getByLabelText(/paid clips per day/i), { target: { value: '8' } })
    await user.click(within(d).getByLabelText(/hold new clips/i))
    await user.click(within(d).getByRole('button', { name: /save limits/i }))
    await settle()

    expect(text(d)).toContain('Limits file is read-only')
    expect(text(d)).not.toContain('Limits saved.')

    await user.keyboard('{Escape}')
    await settle()
    const d2 = await openSettingsTab(user, 'Bot and limits')
    expect(readLimitsControls(d2).paid_per_day).toBe(4)
    expect(readLimitsControls(d2).hold_new_clips).toBe(false)
  })
})

describe('UX-C Fixed-seed random-order state-machine model test across ALL controls (seed 20261228)', () => {
  function mulberry32(seed: number) {
    let a = seed >>> 0
    return () => {
      a |= 0
      a = (a + 0x6d2b79f5) | 0
      let t = Math.imul(a ^ (a >>> 15), 1 | a)
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296
    }
  }

  it('matches an independent rule-based model across 24 random changes, saves, discards, closes, screen switches, and reopenings', async () => {
    const rng = mulberry32(20261228)
    const pick = <T,>(arr: readonly T[]): T => arr[Math.floor(rng() * arr.length)]

    // Independent model derived strictly from the rules
    const model = {
      limits: {
        posting_start_hour: 9,
        posting_end_hour: 22,
        paid_per_day: 3,
        min_gap_minutes: 45,
        disk_cap_gb: 20,
        hold_new_clips: false
      } as StatefulLimits,
      appeals: { mode: 'ask' as 'ask' | 'auto' | 'off', about: 'Seeded note' },
      llm: 'publik' as 'publik' | 'claude' | 'gemini' | 'ollama',
      accounts: [
        { id: 'm1', handle: 'zz_m1', posting: false, paused: false },
        { id: 'm2', handle: 'zz_m2', posting: true, paused: false },
        { id: 'm3', handle: 'zz_m3', posting: false, paused: true }
      ]
    }

    const { user } = await home({ llm: model.llm }, f => {
      withAccounts([
        { id: 'm1', platform: 'youtube', handle: 'zz_m1', state: 'connected', posting: false },
        { id: 'm2', platform: 'instagram', handle: 'zz_m2', state: 'connected', posting: true },
        { id: 'm3', platform: 'tiktok', handle: 'zz_m3', state: 'paused', posting: false }
      ])(f)
      installStatefulUxBridge(f, {
        limits: { ...model.limits },
        appeals: { ...model.appeals }
      })
    })

    const MODE_LABEL = { ask: 'Ask before sending', auto: 'Auto-send strong', off: 'Off' } as const
    const ENGINE_LABEL = {
      publik: 'Publik API',
      claude: 'Claude Code',
      gemini: 'Gemini key',
      ollama: 'Local Ollama'
    } as const
    const SCREENS = ['Studio', 'Clips', 'Campaigns', 'Appeals', 'Research'] as const

    for (let step = 0; step < 24; step++) {
      const op = Math.floor(rng() * 6)

      if (op === 0) {
        // Edit 1 or 2 limits controls and SAVE
        const d = await openSettingsTab(user, 'Bot and limits')
        const next: StatefulLimits = { ...model.limits }
        const start = pick([6, 8, 9, 10, 12])
        const end = pick([18, 20, 22, 23])
        const paid = pick([1, 3, 5, 7, 10])
        const gap = pick([15, 30, 45, 90, 120])
        const cap = pick([10, 20, 50, 120, 300])
        const hold = rng() > 0.5

        const fieldChoice = step % 6
        if (fieldChoice === 0) {
          next.posting_start_hour = start
          fireEvent.change(within(d).getByLabelText(/posting starts/i), { target: { value: String(start) } })
        } else if (fieldChoice === 1) {
          next.posting_end_hour = end
          fireEvent.change(within(d).getByLabelText(/posting ends/i), { target: { value: String(end) } })
        } else if (fieldChoice === 2) {
          next.paid_per_day = paid
          fireEvent.change(within(d).getByLabelText(/paid clips per day/i), { target: { value: String(paid) } })
        } else if (fieldChoice === 3) {
          next.min_gap_minutes = gap
          fireEvent.change(within(d).getByLabelText(/minimum gap/i), { target: { value: String(gap) } })
        } else if (fieldChoice === 4) {
          next.disk_cap_gb = cap
          fireEvent.change(within(d).getByLabelText(/disk cap/i), { target: { value: String(cap) } })
        } else {
          next.hold_new_clips = hold
          const cb = within(d).getByLabelText(/hold new clips/i) as HTMLInputElement
          if (cb.checked !== hold) await user.click(cb)
        }

        await user.click(within(d).getByRole('button', { name: /save limits/i }))
        await settle()
        model.limits = next
        await user.keyboard('{Escape}')
        await settle()
      } else if (op === 1) {
        // Edit a limit control WITHOUT saving -> close -> must NOT mutate model
        const d = await openSettingsTab(user, 'Bot and limits')
        const unsaved = model.limits.paid_per_day === 10 ? 2 : 10
        fireEvent.change(within(d).getByLabelText(/paid clips per day/i), { target: { value: String(unsaved) } })
        await user.keyboard('{Escape}')
        await settle()
      } else if (op === 2) {
        // Edit Appeals mode and/or about text and SAVE
        const d = await openSettingsTab(user, 'Appeals')
        const nextMode = pick(['ask', 'auto', 'off'] as const)
        const nextAbout = `Note step ${step}`
        await user.click(within(d).getByRole('button', { name: MODE_LABEL[nextMode] }))
        fireEvent.change(within(d).getByLabelText(/how you edit/i), { target: { value: nextAbout } })
        await user.click(within(d).getByRole('button', { name: /save appeal settings/i }))
        await settle()
        model.appeals = { mode: nextMode, about: nextAbout }
        await user.keyboard('{Escape}')
        await settle()
      } else if (op === 3) {
        // Switch AI engine
        const d = await openSettingsTab(user, 'AI and keys')
        const nextEngine = pick(['publik', 'claude', 'gemini', 'ollama'] as const)
        await user.click(within(d).getByRole('button', { name: ENGINE_LABEL[nextEngine] }))
        await settle()
        model.llm = nextEngine
        await user.keyboard('{Escape}')
        await settle()
      } else if (op === 4) {
        // Toggle an account row Posting switch
        const acc = pick(model.accounts)
        await user.click(toggle(rowOf(acc.id)!))
        await settle()
        const d = topDialog()
        if (d && /turn posting on/i.test(text(d))) await press(user, /turn posting on/i, d)
        acc.posting = !acc.posting
      } else {
        // Pause or Resume an account row
        const acc = pick(model.accounts)
        if (acc.paused) {
          await user.click(within(rowOf(acc.id)!).getByRole('button', { name: /^resume$/i }))
          await settle()
          acc.paused = false
        } else {
          await user.click(within(rowOf(acc.id)!).getByRole('button', { name: /more actions/i }))
          await settle()
          await user.click(screen.getByRole('menuitem', { name: /^pause$/i }))
          await settle()
          acc.paused = true
        }
      }

      // Periodically switch screen and verify the ENTIRE state of ALL controls against the model
      if (step % 4 === 3 || step === 23) {
        const dest = pick(SCREENS)
        await user.click(tab(dest))
        await settle()
        await user.click(tab('Home'))
        await settle()

        // Verify all 3 account rows
        for (const acc of model.accounts) {
          const r = rowOf(acc.id)!
          expect(toggle(r).getAttribute('aria-checked'), `step ${step} ${acc.handle} posting`).toBe(String(acc.posting))
          if (acc.paused) expect(text(r), `step ${step} ${acc.handle} paused`).toMatch(/paused/i)
          else expect(text(r), `step ${step} ${acc.handle} active`).not.toMatch(/paused/i)
        }

        // Verify all 3 Settings tabs (AI and keys, Bot and limits, Appeals)
        const d = await openSettingsTab(user, 'AI and keys')
        expect(readActiveEngine(d), `step ${step} AI engine`).toBe(model.llm)

        await user.click(within(d).getByRole('tab', { name: /bot and limits/i }))
        await settle()
        expect(readLimitsControls(d), `step ${step} limits`).toEqual(model.limits)

        await user.click(within(d).getByRole('tab', { name: /appeals/i }))
        await settle()
        expect(readActiveAppealMode(d), `step ${step} appeals mode`).toBe(model.appeals.mode)
        expect((within(d).getByLabelText(/how you edit/i) as HTMLTextAreaElement).value, `step ${step} appeals about`).toBe(
          model.appeals.about
        )

        await user.keyboard('{Escape}')
        await settle()
      }
    }
  }, 30000)
})
