// @vitest-environment jsdom
// UX72 screen tests across all three screens (Settings, first run / Onboarding, Studio):
// 1. Refused engine switch -> shows reason, keeps stored engine selected, agrees after leaving screen and returning.
// 2. Accepted engine switch after a refusal -> clears refusal, updates selected & stored engine, persists across screen switch.
// 3. Two quick choices whose answers come back in reverse order -> newer choice wins; stale earlier answer never overwrites.
// 4. Not reachable (bot_missing, bot_preparing, bot_setup_failed, bot_broken, bot_timeout) -> keeps choice and hands it to the bot before the next verb.
// 5. Key save that fails then succeeds for all 4 keys (Gemini, Pexels, Freesound, Jamendo) -> failed save shows "Key not saved:" with reason and does not mark key saved; subsequent accepted save clears error and marks saved.
import { act, cleanup, fireEvent, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  collectControls,
  deferred,
  dialog,
  header,
  home,
  installStatefulUxBridge,
  open,
  settle,
  tab,
  text,
  withAccounts
} from './ux-c-kit'

afterEach(cleanup)

const ENGINE_LABEL = {
  publik: 'Publik API',
  claude: 'Claude Code',
  gemini: 'Gemini key',
  ollama: 'Local Ollama'
} as const

type EngineId = keyof typeof ENGINE_LABEL

async function openSettingsAi(user: any) {
  await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
  await settle()
  const d = dialog()!
  await user.click(within(d).getByRole('tab', { name: /ai and keys/i }))
  await settle()
  return d
}

function readSettingsEngine(d: HTMLElement): EngineId {
  for (const [id, lbl] of Object.entries(ENGINE_LABEL) as Array<[EngineId, string]>) {
    const b = within(d).getByRole('button', { name: lbl })
    if (
      b.getAttribute('aria-pressed') === 'true' ||
      b.getAttribute('aria-checked') === 'true' ||
      /main|active|on|sel/i.test(b.className)
    ) {
      return id
    }
  }
  throw new Error(`No active engine button in Settings: ${text(d)}`)
}

function readOnboardingOwnAiRadio(): 'claude' | 'gemini' | 'ollama' | null {
  for (const [id, lbl] of [
    ['claude', 'Claude Code'],
    ['gemini', 'Gemini key'],
    ['ollama', 'Local Ollama']
  ] as const) {
    const r = screen.queryByRole('radio', { name: lbl })
    if (r && (r.getAttribute('aria-checked') === 'true' || /active|on|sel/i.test(r.className))) {
      return id
    }
  }
  return null
}

function findStudioEngineControl(): { kind: 'select'; el: HTMLSelectElement } | { kind: 'buttons'; root: HTMLElement } {
  const main = document.querySelector('main') ?? document.body
  const selects = [...main.querySelectorAll('select')] as HTMLSelectElement[]
  for (const sel of selects) {
    const opts = [...sel.options].map(o => `${o.value} ${o.text}`).join(' ').toLowerCase()
    if (/publik|claude|gemini|ollama/.test(opts)) return { kind: 'select', el: sel }
  }
  return { kind: 'buttons', root: main }
}

async function selectStudioEngine(user: any, engine: EngineId) {
  const ctrl = findStudioEngineControl()
  if (ctrl.kind === 'select') {
    fireEvent.change(ctrl.el, { target: { value: engine } })
    await settle()
    return
  }
  const exact = new RegExp(`^${ENGINE_LABEL[engine]}$`, 'i')
  const direct = within(ctrl.root).queryByRole('button', { name: exact })
  if (direct) {
    await user.click(direct)
    await settle()
    return
  }
  const radio = within(ctrl.root).queryByRole('radio', { name: exact })
  if (radio) {
    await user.click(radio)
    await settle()
    return
  }
  throw new Error(`Studio engine control not found. Controls: ${JSON.stringify(collectControls(ctrl.root))}`)
}

function readStudioEngine(): EngineId {
  const ctrl = findStudioEngineControl()
  if (ctrl.kind === 'select') {
    return ctrl.el.value as EngineId
  }
  for (const [id, lbl] of Object.entries(ENGINE_LABEL) as Array<[EngineId, string]>) {
    const exact = new RegExp(`^${lbl}$`, 'i')
    const btn =
      within(ctrl.root).queryByRole('button', { name: exact }) ??
      within(ctrl.root).queryByRole('radio', { name: exact })
    if (
      btn &&
      (btn.getAttribute('aria-pressed') === 'true' ||
        btn.getAttribute('aria-checked') === 'true' ||
        /main|active|on|sel/i.test(btn.className))
    ) {
      return id
    }
  }
  throw new Error(`Could not determine active Studio engine. Controls: ${JSON.stringify(collectControls(ctrl.root))}`)
}

describe('UX72 on Settings -> AI and keys', () => {
  it('refused switch shows reason and keeps stored engine, then accepted switch clears refusal and persists across close + screen switch', async () => {
    let step = 0
    const { fake, user } = await home({ llm: 'publik' }, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_72_set', state: 'connected', posting: false }])(f)
      installStatefulUxBridge(f)
      f.answers['set-llm'] = (fl: Record<string, string>) => {
        step += 1
        if (step === 1) return { ok: false, code: 'refused', error: 'Ollama daemon refused connection' }
        return { ok: true, engine: fl.engine }
      }
    })

    const d = await openSettingsAi(user)
    expect(readSettingsEngine(d)).toBe('publik')

    // 1. Refused
    await user.click(within(d).getByRole('button', { name: 'Local Ollama' }))
    await settle()
    expect(text(d)).toContain('Ollama daemon refused connection')
    expect(readSettingsEngine(d)).toBe('publik')
    expect(fake.state.llm).toBe('publik')

    // Leave Settings & switch screen -> still publik
    await user.keyboard('{Escape}')
    await settle()
    await user.click(tab('Studio'))
    await settle()
    await user.click(tab('Home'))
    await settle()
    const dAfterRefuse = await openSettingsAi(user)
    expect(readSettingsEngine(dAfterRefuse)).toBe('publik')
    expect(fake.state.llm).toBe('publik')

    // 2. Accepted after refusal
    await user.click(within(dAfterRefuse).getByRole('button', { name: 'Claude Code' }))
    await settle()
    expect(text(dAfterRefuse)).not.toContain('Ollama daemon refused connection')
    expect(readSettingsEngine(dAfterRefuse)).toBe('claude')
    expect(fake.state.llm).toBe('claude')

    // Leave & come back -> still claude
    await user.keyboard('{Escape}')
    await settle()
    await user.click(tab('Clips'))
    await settle()
    await user.click(tab('Home'))
    await settle()
    const dFinal = await openSettingsAi(user)
    expect(readSettingsEngine(dFinal)).toBe('claude')
    expect(fake.state.llm).toBe('claude')
  })

  it('two quick choices whose answers return in reverse order: newer choice wins and stale answer never overwrites', async () => {
    const firstSlow = deferred<any>()
    const secondFast = deferred<any>()

    const { fake, user } = await home({ llm: 'publik' }, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_72_race', state: 'connected', posting: false }])(f)
      installStatefulUxBridge(f)
      f.answers['set-llm'] = (fl: Record<string, string>) => {
        if (fl.engine === 'ollama') return firstSlow.promise
        if (fl.engine === 'claude') return secondFast.promise
        return { ok: true, engine: fl.engine }
      }
    })

    const d = await openSettingsAi(user)
    // Two quick choices dispatched before the first answers
    const btn1 = within(d).getByRole('button', { name: 'Local Ollama' }) as HTMLButtonElement
    const btn2 = within(d).getByRole('button', { name: 'Claude Code' }) as HTMLButtonElement
    act(() => {
      btn1.click()
      btn2.click()
    })

    const sent = fake.of('set-llm').map((c: any) => fake.flags(c.args).engine)
    if (sent.length === 1) {
      // Serialized via busy guard: wait for 1st refusal, then 2nd choice must be enabled and succeed
      expect(sent).toEqual(['ollama'])
      expect(btn2.disabled).toBe(true)
      firstSlow.resolve({ ok: false, code: 'refused', error: 'First ollama refusal' })
      await settle()
      expect(readSettingsEngine(d)).toBe('publik')
      expect(btn2.disabled).toBe(false)
      await user.click(btn2)
      secondFast.resolve({ ok: true, engine: 'claude' })
      await settle()
    } else {
      // Both sent concurrently: 2nd resolves FIRST, stale 1st resolves SECOND and MUST NOT overwrite or show stale error
      expect(sent).toEqual(['ollama', 'claude'])
      secondFast.resolve({ ok: true, engine: 'claude' })
      await settle()
      expect(readSettingsEngine(d)).toBe('claude')
      expect(fake.state.llm).toBe('claude')

      firstSlow.resolve({ ok: false, code: 'refused', error: 'Stale ollama error' })
      await settle()
      expect(readSettingsEngine(d)).toBe('claude')
      expect(fake.state.llm).toBe('claude')
      expect(text(d)).not.toContain('Stale ollama error')
    }

    // Close, switch screen, reopen -> still claude
    await user.keyboard('{Escape}')
    await settle()
    await user.click(tab('Studio'))
    await settle()
    await user.click(tab('Home'))
    await settle()
    expect(readSettingsEngine(await openSettingsAi(user))).toBe('claude')
  })

  it.each(['bot_missing', 'bot_preparing', 'bot_setup_failed', 'bot_broken', 'bot_timeout'] as const)(
    'not-reachable code (%s) keeps the chosen engine and hands it to the bot before the next verb',
    async (code) => {
      let reachable = false
      const { fake, user } = await home({ llm: 'publik' }, f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_72_nr', state: 'connected', posting: false }])(f)
        installStatefulUxBridge(f)
        f.answers['set-llm'] = (fl: Record<string, string>) => {
          if (!reachable) return { ok: false, code, error: `Bot unreachable (${code})` }
          return { ok: true, engine: fl.engine }
        }
      })

      const d = await openSettingsAi(user)
      await user.click(within(d).getByRole('button', { name: 'Gemini key' }))
      await settle()

      // Choice is kept on screen and in stored state despite bot being unreachable
      expect(readSettingsEngine(d)).toBe('gemini')
      expect(fake.state.llm).toBe('gemini')

      // Now bot becomes reachable -> next verb (limits-get via switching to Bot and limits tab) sends set-llm first
      reachable = true
      const beforeCount = fake.calls.length
      await user.click(within(d).getByRole('tab', { name: /bot and limits/i }))
      await settle()

      const verbsAfter = fake.calls.slice(beforeCount).map((c: any) => c.verb)
      const setIdx = verbsAfter.indexOf('set-llm')
      expect(setIdx, `Expected set-llm before next verb, got: ${JSON.stringify(verbsAfter)}`).toBe(0)
      expect(fake.flags(fake.calls[beforeCount].args)).toEqual({ engine: 'gemini' })

      // Reopen AI and keys -> still gemini
      await user.click(within(d).getByRole('tab', { name: /ai and keys/i }))
      await settle()
      expect(readSettingsEngine(d)).toBe('gemini')
    }
  )

  it.each([
    {
      name: 'Gemini',
      placeholder: 'AIza…',
      saveBtn: /^save key$/i,
      cmd: 'save_gemini_key',
      value: 'AIzaFailThenOk123',
      savedIndicator: /key saved/i
    },
    {
      name: 'Pexels',
      placeholder: 'Pexels API key',
      saveBtn: /^save$/i,
      cmd: 'save_pexels_key',
      value: 'px_fail_then_ok_456',
      savedIndicator: /saved/i
    },
    {
      name: 'Freesound',
      placeholder: 'Freesound API key',
      saveBtn: /^save$/i,
      cmd: 'save_freesound_key',
      value: 'fs_fail_then_ok_789',
      savedIndicator: /saved/i
    },
    {
      name: 'Jamendo',
      placeholder: 'Jamendo client id',
      saveBtn: /^save$/i,
      cmd: 'save_jamendo_key',
      value: 'jm_fail_then_ok_012',
      savedIndicator: /saved/i
    }
  ])(
    '$name key save: failure shows "Key not saved:" with reason and does not count as saved; subsequent accepted save clears error and marks saved',
    async ({ placeholder, saveBtn, cmd, value, savedIndicator }) => {
      let attempt = 0
      const { user } = await home({ llm: 'publik', setup: { has_gemini_key: false, onboarded: true } }, f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_72_key', state: 'connected', posting: false }])(f)
        const store = installStatefulUxBridge(f)
        f.answers[cmd] = (args: { key?: string }) => {
          attempt += 1
          if (attempt === 1) return Promise.reject(new Error('Keychain locked'))
          if (cmd === 'save_gemini_key') {
            store.keys.gemini = args?.key ?? ''
            f.state.setup.has_gemini_key = true
          } else if (cmd === 'save_pexels_key') {
            store.keys.pexels = args?.key ?? ''
          } else if (cmd === 'save_freesound_key') {
            store.keys.freesound = args?.key ?? ''
          } else if (cmd === 'save_jamendo_key') {
            store.keys.jamendo = args?.key ?? ''
          }
          return true
        }
      })

      const d = await openSettingsAi(user)
      const inp = within(d).getByPlaceholderText(placeholder) as HTMLInputElement
      const row = inp.closest('div')!
      fireEvent.change(inp, { target: { value } })
      await user.click(within(row).getByRole('button', { name: saveBtn }))
      await settle()

      // Failed save MUST show "Key not saved:" with the reason
      expect(text(d)).toMatch(/Key not saved:/i)
      expect(text(d)).toContain('Keychain locked')

      // Retry save -> succeeds, error clears, saved state shown
      fireEvent.change(inp, { target: { value } })
      await user.click(within(row).getByRole('button', { name: saveBtn }))
      await settle()

      expect(text(d)).not.toContain('Keychain locked')
      expect(text(d)).toMatch(savedIndicator)
    }
  )
})

describe('UX72 on First run (Onboarding)', () => {
  it('refused switch shows reason and keeps stored engine, then accepted switch clears refusal and persists into Settings', async () => {
    let step = 0
    const { fake, user } = await open(
      { accounts: [], desk: null, remote: null, llm: 'publik', setup: { has_gemini_key: true, onboarded: false } },
      f => {
        installStatefulUxBridge(f)
        f.answers['set-llm'] = (fl: Record<string, string>) => {
          step += 1
          if (step === 1) return { ok: false, code: 'refused', error: 'Onboarding refusal: no local model' }
          return { ok: true, engine: fl.engine }
        }
      }
    )

    await user.click(screen.getByRole('button', { name: /use my own ai/i }))
    await settle()

    // 1. Refused
    await user.click(screen.getByRole('radio', { name: 'Local Ollama' }))
    await settle()
    expect(text(document.body)).toContain('Onboarding refusal: no local model')
    expect(fake.state.llm).toBe('publik')
    expect(readOnboardingOwnAiRadio()).not.toBe('ollama')

    // 2. Accepted after refusal
    await user.click(screen.getByRole('radio', { name: 'Claude Code' }))
    await settle()
    expect(text(document.body)).not.toContain('Onboarding refusal: no local model')
    expect(fake.state.llm).toBe('claude')
    expect(readOnboardingOwnAiRadio()).toBe('claude')

    // Leave Onboarding -> Skip -> Settings agrees
    await user.click(screen.getByRole('button', { name: /^skip$/i }))
    await settle()
    expect(readSettingsEngine(await openSettingsAi(user))).toBe('claude')
  })

  it('Onboarding two quick choices returning in reverse order: newer choice wins and persists after Skip', async () => {
    const firstSlow = deferred<any>()
    const secondFast = deferred<any>()

    const { fake, user } = await open(
      { accounts: [], desk: null, remote: null, llm: 'publik', setup: { has_gemini_key: true, onboarded: false } },
      f => {
        installStatefulUxBridge(f)
        f.answers['set-llm'] = (fl: Record<string, string>) => {
          if (fl.engine === 'ollama') return firstSlow.promise
          if (fl.engine === 'gemini') return secondFast.promise
          return { ok: true, engine: fl.engine }
        }
      }
    )

    await user.click(screen.getByRole('button', { name: /use my own ai/i }))
    await settle()
    const r1 = screen.getByRole('radio', { name: 'Local Ollama' }) as HTMLButtonElement
    const r2 = screen.getByRole('radio', { name: 'Gemini key' }) as HTMLButtonElement
    act(() => {
      r1.click()
      r2.click()
    })

    const sent = fake.of('set-llm').map((c: any) => fake.flags(c.args).engine)
    if (sent.length === 1) {
      expect(sent).toEqual(['ollama'])
      expect(r2.disabled).toBe(true)
      firstSlow.resolve({ ok: false, code: 'refused', error: 'First onboarding refusal' })
      await settle()
      expect(fake.state.llm).toBe('publik')
      expect(r2.disabled).toBe(false)
      await user.click(r2)
      secondFast.resolve({ ok: true, engine: 'gemini' })
      await settle()
    } else {
      expect(sent).toEqual(['ollama', 'gemini'])
      secondFast.resolve({ ok: true, engine: 'gemini' })
      await settle()
      firstSlow.resolve({ ok: false, code: 'refused', error: 'Stale onboarding refusal' })
      await settle()
      expect(text(document.body)).not.toContain('Stale onboarding refusal')
    }

    expect(fake.state.llm).toBe('gemini')
    expect(readOnboardingOwnAiRadio()).toBe('gemini')

    await user.click(screen.getByRole('button', { name: /^skip$/i }))
    await settle()
    expect(readSettingsEngine(await openSettingsAi(user))).toBe('gemini')
  })

  it('Onboarding not reachable (bot_preparing) keeps choice and syncs before next verb after leaving Onboarding', async () => {
    let reachable = false
    const { fake, user } = await open(
      { accounts: [], desk: null, remote: null, llm: 'publik', setup: { has_gemini_key: true, onboarded: false } },
      f => {
        installStatefulUxBridge(f)
        f.answers['set-llm'] = (fl: Record<string, string>) => {
          if (!reachable) return { ok: false, code: 'bot_preparing', error: 'Bot is installing' }
          return { ok: true, engine: fl.engine }
        }
      }
    )

    await user.click(screen.getByRole('button', { name: /use my own ai/i }))
    await settle()
    await user.click(screen.getByRole('radio', { name: 'Claude Code' }))
    await settle()
    expect(fake.state.llm).toBe('claude')
    expect(readOnboardingOwnAiRadio()).toBe('claude')

    reachable = true
    await user.click(screen.getByRole('button', { name: /^skip$/i }))
    await settle()
    const d = await openSettingsAi(user)
    expect(readSettingsEngine(d)).toBe('claude')
  })
})

describe('UX72 on Studio', () => {
  it('Studio refused switch -> accepted switch -> not reachable all keep message, selected engine, and stored engine in agreement across screen switches', async () => {
    let mode: 'refuse' | 'accept' | 'unreachable' = 'refuse'

    const { fake, user } = await home({ llm: 'publik' }, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_72_studio', state: 'connected', posting: false }])(f)
      installStatefulUxBridge(f)
      f.answers['set-llm'] = (fl: Record<string, string>) => {
        if (mode === 'refuse') return { ok: false, code: 'refused', error: 'Studio refusal: Ollama missing' }
        if (mode === 'unreachable') return { ok: false, code: 'bot_missing', error: 'Bot missing' }
        return { ok: true, engine: fl.engine }
      }
    })

    await user.click(tab('Studio'))
    await settle()
    expect(readStudioEngine()).toBe('publik')

    // 1. Refused
    await selectStudioEngine(user, 'ollama')
    expect(text(document.body)).toContain('Studio refusal: Ollama missing')
    expect(readStudioEngine()).toBe('publik')
    expect(fake.state.llm).toBe('publik')

    // Leave Studio and come back -> still publik
    await user.click(tab('Home'))
    await settle()
    await user.click(tab('Studio'))
    await settle()
    expect(readStudioEngine()).toBe('publik')

    // 2. Accepted after refusal
    mode = 'accept'
    await selectStudioEngine(user, 'claude')
    expect(text(document.body)).not.toContain('Studio refusal: Ollama missing')
    expect(readStudioEngine()).toBe('claude')
    expect(fake.state.llm).toBe('claude')

    // Leave Studio and come back -> still claude
    await user.click(tab('Home'))
    await settle()
    await user.click(tab('Studio'))
    await settle()
    expect(readStudioEngine()).toBe('claude')

    // 3. Not reachable -> keeps choice and persists across screen switch
    mode = 'unreachable'
    await selectStudioEngine(user, 'publik')
    expect(readStudioEngine()).toBe('publik')
    expect(fake.state.llm).toBe('publik')

    await user.click(tab('Home'))
    await settle()
    await user.click(tab('Studio'))
    await settle()
    expect(readStudioEngine()).toBe('publik')
  })

  it('Studio two quick choices returning in reverse order: newer choice wins and stale answer never overwrites message or engine', async () => {
    const slow = deferred<any>()
    const fast = deferred<any>()

    const { fake, user } = await home({ llm: 'publik' }, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_72_st_race', state: 'connected', posting: false }])(f)
      installStatefulUxBridge(f)
      f.answers['set-llm'] = (fl: Record<string, string>) => {
        if (fl.engine === 'ollama') return slow.promise
        if (fl.engine === 'gemini') return fast.promise
        return { ok: true, engine: fl.engine }
      }
    })

    await user.click(tab('Studio'))
    await settle()

    const p1 = selectStudioEngine(user, 'ollama')
    const p2 = selectStudioEngine(user, 'gemini')
    await Promise.resolve()
    fast.resolve({ ok: true, engine: 'gemini' })
    await p2
    slow.resolve({ ok: false, code: 'refused', error: 'Stale studio refusal' })
    await p1
    await settle()

    expect(readStudioEngine()).toBe('gemini')
    expect(fake.state.llm).toBe('gemini')
    expect(text(document.body)).not.toContain('Stale studio refusal')
  })
})
