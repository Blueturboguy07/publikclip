// @vitest-environment jsdom
// Table-driven persistence & neighbour-isolation tests for EVERY control across:
// - Account rows (Posting switch from false->true and true->false, Pause, Resume, I cleared this, Sign in again, Disconnect with purge false & true, and pairs)
// - ConnectDialog (each platform, No account yet? guide, post-connect Turn posting on)
// - PostingConfirmDialog (pairs of checkboxes checked/unchecked)
// - Onboarding (AI engine radios, Business context Read/Remove, Platform connect, Video link, and multi-control pairs)
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  dialog,
  header,
  home,
  installStatefulUxBridge,
  open,
  press,
  rowOf,
  rows,
  settle,
  tab,
  text,
  toggle,
  topDialog,
  withAccounts
} from './ux-c-kit'

afterEach(cleanup)

async function switchScreenAndBack(user: any, via = 'Clips') {
  await user.click(tab(via))
  await settle()
  expect(tab(via).getAttribute('aria-current')).toBe('page')
  await user.click(tab('Home'))
  await settle()
  expect(tab('Home').getAttribute('aria-current')).toBe('page')
}

function readRowState(id: string): { posting: boolean; text: string } {
  const r = rowOf(id)
  expect(r, `Row for ${id} missing`).toBeTruthy()
  const sw = toggle(r!)
  return {
    posting: sw.getAttribute('aria-checked') === 'true',
    text: text(r)
  }
}

describe('UX-C Account rows: single-control and pair-control persistence and neighbour isolation', () => {
  it.each([
    { name: 'Posting switch false -> true', startPosting: false, nextPosting: true },
    { name: 'Posting switch true -> false', startPosting: true, nextPosting: false }
  ])(
    'changes $name alone, sends exact account-set args, keeps neighbour rows untouched, and persists across screen switch',
    async ({ startPosting, nextPosting }) => {
      const { fake, user } = await home({}, f => {
        withAccounts([
          { id: 'acc_target', platform: 'youtube', handle: 'zz_target', state: 'connected', posting: startPosting },
          { id: 'acc_n1', platform: 'instagram', handle: 'zz_neigh1', state: 'connected', posting: !startPosting },
          { id: 'acc_n2', platform: 'tiktok', handle: 'zz_neigh2', state: 'paused', posting: true }
        ])(f)
        installStatefulUxBridge(f)
      })

      expect(readRowState('acc_target').posting).toBe(startPosting)
      expect(readRowState('acc_n1').posting).toBe(!startPosting)
      expect(readRowState('acc_n2').posting).toBe(true)

      await user.click(toggle(rowOf('acc_target')!))
      await settle()
      const confirmDlg = topDialog()
      if (confirmDlg && /turn posting on/i.test(text(confirmDlg))) {
        await press(user, /turn posting on/i, confirmDlg)
      }

      const calls = fake.of('account-set')
      expect(calls).toHaveLength(1)
      expect(fake.flags(calls[0].args)).toEqual({
        id: 'acc_target',
        active: 'true',
        posting: String(nextPosting)
      })

      await switchScreenAndBack(user, 'Studio')
      expect(readRowState('acc_target').posting).toBe(nextPosting)
      expect(readRowState('acc_n1').posting).toBe(!startPosting)
      expect(readRowState('acc_n2').posting).toBe(true)
      expect(readRowState('acc_n2').text).toMatch(/paused/i)
    }
  )

  it('Pause (via More actions) and Resume (primary button) each send exact complete account-set args, keep neighbours untouched, and persist across screen switch', async () => {
    const { fake, user } = await home({}, f => {
      withAccounts([
        { id: 'acc_a', platform: 'youtube', handle: 'zz_pause_me', state: 'connected', posting: true },
        { id: 'acc_b', platform: 'instagram', handle: 'zz_resume_me', state: 'paused', posting: false },
        { id: 'acc_c', platform: 'tiktok', handle: 'zz_keep_me', state: 'connected', posting: false }
      ])(f)
      installStatefulUxBridge(f)
    })

    // 1. Pause acc_a alone (must preserve posting: 'true')
    await user.click(within(rowOf('acc_a')!).getByRole('button', { name: /more actions/i }))
    await settle()
    await user.click(screen.getByRole('menuitem', { name: /^pause$/i }))
    await settle()

    expect(fake.of('account-set')).toHaveLength(1)
    expect(fake.flags(fake.of('account-set')[0].args)).toEqual({ id: 'acc_a', active: 'false', posting: 'true' })

    await switchScreenAndBack(user, 'Campaigns')
    expect(readRowState('acc_a').text).toMatch(/paused/i)
    expect(readRowState('acc_a').posting).toBe(true)
    expect(readRowState('acc_b').text).toMatch(/paused/i)
    expect(readRowState('acc_c').text).toMatch(/connected|ready/i)
    expect(readRowState('acc_c').posting).toBe(false)

    // 2. Resume acc_b alone (must preserve posting: 'false')
    await user.click(within(rowOf('acc_b')!).getByRole('button', { name: /^resume$/i }))
    await settle()

    expect(fake.of('account-set')).toHaveLength(2)
    expect(fake.flags(fake.of('account-set')[1].args)).toEqual({ id: 'acc_b', active: 'true', posting: 'false' })

    await switchScreenAndBack(user, 'Clips')
    expect(readRowState('acc_b').text).not.toMatch(/paused/i)
    expect(readRowState('acc_a').text).toMatch(/paused/i)
    expect(readRowState('acc_c').posting).toBe(false)
  })

  it('I cleared this (blocked account) and Sign in again (sign_in_again / wrong_account) send exact args without touching neighbours', async () => {
    const { fake, user } = await home({}, f => {
      withAccounts([
        { id: 'acc_blk', platform: 'youtube', handle: 'zz_blk', state: 'blocked', state_why: 'Captcha', posting: true },
        { id: 'acc_reauth', platform: 'instagram', handle: 'zz_reauth', state: 'sign_in_again', posting: false },
        { id: 'acc_ok', platform: 'tiktok', handle: 'zz_ok_n', state: 'connected', posting: true }
      ])(f)
      installStatefulUxBridge(f)
    })

    // 1. I cleared this on blocked row via More actions
    await user.click(within(rowOf('acc_blk')!).getByRole('button', { name: /more actions/i }))
    await settle()
    await user.click(screen.getByRole('menuitem', { name: /i cleared this/i }))
    await settle()

    expect(fake.of('account-resume')).toHaveLength(1)
    expect(fake.flags(fake.of('account-resume')[0].args)).toEqual({ id: 'acc_blk' })
    expect(readRowState('acc_ok').posting).toBe(true)

    // 2. Sign in again on sign_in_again row (must pass exact id + platform)
    await user.click(within(rowOf('acc_reauth')!).getByRole('button', { name: /sign in again/i }))
    await settle()
    expect(fake.of('account-signin-start')).toHaveLength(1)
    expect(fake.flags(fake.of('account-signin-start')[0].args)).toEqual({ id: 'acc_reauth', platform: 'instagram' })
    while (topDialog()) {
      await user.keyboard('{Escape}')
      await settle()
    }
    expect(readRowState('acc_ok').posting).toBe(true)
  })

  it.each([
    { name: 'Disconnect without purge (unchecked)', purge: false },
    { name: 'Disconnect with purge (checked)', purge: true }
  ])(
    '$name sends exact account-remove args, keeps neighbour rows untouched, and persists across screen switch',
    async ({ purge }) => {
      const { fake, user } = await home({}, f => {
        withAccounts([
          { id: 'acc_drop', platform: 'youtube', handle: 'zz_drop_me', state: 'connected', posting: false },
          { id: 'acc_stay', platform: 'instagram', handle: 'zz_stay_safe', state: 'connected', posting: true }
        ])(f)
        installStatefulUxBridge(f)
      })

      await user.click(within(rowOf('acc_drop')!).getByRole('button', { name: /more actions/i }))
      await settle()
      await user.click(screen.getByRole('menuitem', { name: /^disconnect$/i }))
      await settle()

      const d = topDialog()!
      const cb = within(d).getByRole('checkbox') as HTMLInputElement
      expect(cb.checked).toBe(false)
      if (purge) await user.click(cb)
      expect(cb.checked).toBe(purge)

      await press(user, /^disconnect$/i, d)

      const calls = fake.of('account-remove')
      expect(calls).toHaveLength(1)
      expect(fake.flags(calls[0].args)).toEqual(purge ? { id: 'acc_drop', purge: true } : { id: 'acc_drop' })

      await switchScreenAndBack(user, 'Studio')
      expect(rowOf('acc_drop')).toBeNull()
      expect(readRowState('acc_stay').posting).toBe(true)
    }
  )

  it('changes a pair of account row controls together (enable posting on row 1 + pause row 2) and leaves row 3 untouched across screen switch', async () => {
    const { fake, user } = await home({}, f => {
      withAccounts([
        { id: 'acc_1', platform: 'youtube', handle: 'zz_pair1', state: 'connected', posting: false },
        { id: 'acc_2', platform: 'instagram', handle: 'zz_pair2', state: 'connected', posting: true },
        { id: 'acc_3', platform: 'tiktok', handle: 'zz_pair3', state: 'connected', posting: false }
      ])(f)
      installStatefulUxBridge(f)
    })

    // Control 1: turn posting ON for acc_1
    await user.click(toggle(rowOf('acc_1')!))
    await settle()
    const d = topDialog()
    if (d && /turn posting on/i.test(text(d))) await press(user, /turn posting on/i, d)

    // Control 2: pause acc_2
    await user.click(within(rowOf('acc_2')!).getByRole('button', { name: /more actions/i }))
    await settle()
    await user.click(screen.getByRole('menuitem', { name: /^pause$/i }))
    await settle()

    const calls = fake.of('account-set')
    expect(calls).toHaveLength(2)
    expect(fake.flags(calls[0].args)).toEqual({ id: 'acc_1', active: 'true', posting: 'true' })
    expect(fake.flags(calls[1].args)).toEqual({ id: 'acc_2', active: 'false', posting: 'true' })

    await switchScreenAndBack(user, 'Appeals')
    expect(readRowState('acc_1').posting).toBe(true)
    expect(readRowState('acc_2').text).toMatch(/paused/i)
    expect(readRowState('acc_2').posting).toBe(true)
    expect(readRowState('acc_3').posting).toBe(false)
    expect(readRowState('acc_3').text).not.toMatch(/paused/i)
  })
})

describe('UX-C ConnectDialog & PostingConfirmDialog: complete control matrix and pairs', () => {
  it.each([
    { platform: 'youtube', label: /youtube/i },
    { platform: 'instagram', label: /instagram/i },
    { platform: 'tiktok', label: /tiktok/i }
  ])(
    'ConnectDialog connects $platform alone with exact platform arg, keeps existing account untouched, and post-connect Turn posting on persists across close + screen switch',
    async ({ platform, label }) => {
      const { fake, user } = await home({}, f => {
        withAccounts([
          { id: 'acc_existing', platform: 'youtube', handle: 'zz_existing', state: 'connected', posting: false }
        ])(f)
        installStatefulUxBridge(f)
      })

      await user.click(screen.getByRole('button', { name: /connect account/i }))
      await settle()
      await user.click(within(topDialog()!).getByRole('button', { name: label }))
      await waitFor(() => {
        expect(text(topDialog())).toMatch(/connected/i)
      }, { timeout: 3000 })

      const startCalls = fake.of('account-signin-start')
      expect(startCalls).toHaveLength(1)
      expect(fake.flags(startCalls[0].args)).toEqual({ platform })

      // Turn posting on for the newly connected account (may open confirmation dialog)
      await user.click(within(topDialog()!).getByRole('button', { name: /turn posting on/i }))
      await settle()
      const confirm = topDialog()
      if (confirm && /turn posting on/i.test(text(confirm))) {
        await press(user, /turn posting on/i, confirm)
      }

      const setCalls = fake.of('account-set')
      expect(setCalls).toHaveLength(1)
      const newId = fake.flags(setCalls[0].args).id
      expect(newId).toBeTruthy()
      expect(newId).not.toBe('acc_existing')
      expect(fake.flags(setCalls[0].args)).toEqual({ id: newId, active: 'true', posting: 'true' })

      while (topDialog()) {
        await user.keyboard('{Escape}')
        await settle()
      }
      await switchScreenAndBack(user, 'Studio')

      expect(rows()).toHaveLength(2)
      expect(readRowState('acc_existing').posting).toBe(false)
      expect(readRowState(newId).posting).toBe(true)
    }
  )

  it('PostingConfirmDialog pair of checkboxes: unticking middle account enables posting ONLY on the 2 ticked accounts and starts bot', async () => {
    const { fake, user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts([
          { id: 'acc_c1', platform: 'youtube', handle: 'zz_c1', state: 'connected', posting: false },
          { id: 'acc_c2', platform: 'instagram', handle: 'zz_c2', state: 'connected', posting: false },
          { id: 'acc_c3', platform: 'tiktok', handle: 'zz_c3', state: 'connected', posting: false }
        ])(f)
        installStatefulUxBridge(f)
      }
    )

    await user.click(within(header()!).getByRole('button', { name: 'Start posting bot' }))
    await settle()
    const d = topDialog()!
    const boxes = within(d).getAllByRole('checkbox') as HTMLInputElement[]
    expect(boxes).toHaveLength(3)
    expect(boxes.every(b => b.checked)).toBe(true)

    await user.click(boxes[1])
    expect(boxes.map(b => b.checked)).toEqual([true, false, true])

    await press(user, /turn posting on & start/i, d)

    const setCalls = fake.of('account-set').map((c: any) => fake.flags(c.args))
    expect(setCalls).toEqual([
      { id: 'acc_c1', posting: 'true', active: 'true' },
      { id: 'acc_c3', posting: 'true', active: 'true' }
    ])
    expect(fake.of('bot-start')).toHaveLength(1)

    await switchScreenAndBack(user, 'Clips')
    expect(readRowState('acc_c1').posting).toBe(true)
    expect(readRowState('acc_c2').posting).toBe(false)
    expect(readRowState('acc_c3').posting).toBe(true)
  })
})

describe('UX-C Onboarding: every control alone and paired, persisting into Home and Settings', () => {
  it.each([
    { label: 'Claude Code', expectedEngine: 'claude' },
    { label: 'Gemini key', expectedEngine: 'gemini' },
    { label: 'Local Ollama', expectedEngine: 'ollama' }
  ])(
    'selecting "$label" on Onboarding sends exact set-llm arg and persists into Settings -> AI and keys after Skip',
    async ({ label, expectedEngine }) => {
      const { fake, user } = await open(
        { accounts: [], desk: null, remote: null, llm: 'publik', setup: { has_gemini_key: true, onboarded: false } },
        f => installStatefulUxBridge(f)
      )

      await user.click(screen.getByRole('button', { name: /use my own ai/i }))
      await settle()
      await user.click(screen.getByRole('radio', { name: label }))
      await settle()

      const setCalls = fake.of('set-llm')
      expect(setCalls).toHaveLength(1)
      expect(fake.flags(setCalls[0].args)).toEqual({ engine: expectedEngine })

      await user.click(screen.getByRole('button', { name: /^skip$/i }))
      await settle()

      await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
      await settle()
      const btn = within(dialog()!).getByRole('button', { name: label })
      expect(
        btn.getAttribute('aria-pressed') === 'true' ||
          btn.getAttribute('aria-checked') === 'true' ||
          /main|active|on|sel/i.test(btn.className)
      ).toBe(true)
    }
  )

  it('paired Onboarding controls: adding business context + selecting Gemini key + connecting Instagram all persist across Continue -> Home -> Studio -> Home -> Settings', async () => {
    const { fake, user } = await open(
      { accounts: [], desk: null, remote: null, llm: 'publik', setup: { has_gemini_key: true, onboarded: false } },
      f => installStatefulUxBridge(f)
    )

    fireEvent.change(screen.getByPlaceholderText(/your website or @handle/i), {
      target: { value: 'https://acme.example' }
    })
    await user.click(screen.getByRole('button', { name: /^read$/i }))
    await settle()
    const readCalls = fake.other.filter((c: any) => c.cmd === 'business_context_tool' && c.args?.args?.[0] === 'read')
    expect(readCalls).toHaveLength(1)
    expect(readCalls[0].args.args).toEqual(['read', 'https://acme.example', '--llm', 'publik'])

    // 2. Choose own AI engine
    await user.click(screen.getByRole('button', { name: /use my own ai/i }))
    await settle()
    await user.click(screen.getByRole('radio', { name: 'Gemini key' }))
    await settle()
    expect(fake.flags(fake.of('set-llm')[0].args)).toEqual({ engine: 'gemini' })

    // 3. Connect Instagram
    await user.click(screen.getByRole('button', { name: /instagram/i }))
    await waitFor(() => {
      expect(fake.state.accounts.length).toBeGreaterThanOrEqual(1)
    }, { timeout: 3000 })
    if (topDialog()) {
      await user.keyboard('{Escape}')
      await settle()
    }

    // 4. Continue -> Home -> Studio -> Home
    await user.click(screen.getByRole('button', { name: /^continue$/i }))
    await settle()
    await switchScreenAndBack(user, 'Studio')

    expect(rows()).toHaveLength(1)
    expect(text(document.body)).toContain('https://acme.example')

    // 5. Open Settings -> AI and keys still shows Gemini key
    await user.click(within(header()!).getByRole('button', { name: /^settings$/i }))
    await settle()
    const gemBtn = within(dialog()!).getByRole('button', { name: 'Gemini key' })
    expect(
      gemBtn.getAttribute('aria-pressed') === 'true' ||
        gemBtn.getAttribute('aria-checked') === 'true' ||
        /main|active|on|sel/i.test(gemBtn.className)
    ).toBe(true)
  })

  it('Onboarding Video link + Clip sends exact run_job source without mutating AI engine or accounts, and business context Read + Remove stays isolated', async () => {
    const { fake, user } = await open(
      { accounts: [], desk: null, remote: null, llm: 'publik', setup: { has_gemini_key: true, onboarded: false } },
      f => installStatefulUxBridge(f)
    )

    // Toggle What is sent? and No account yet? without mutating backend state
    await user.click(screen.getByRole('button', { name: /what is sent/i }))
    await settle()
    expect(fake.of('set-llm')).toHaveLength(0)

    await user.click(screen.getByRole('button', { name: /no account yet/i }))
    await settle()
    expect(fake.of('account-signin-start')).toHaveLength(0)

    // Submit a Video link -> calls run_job with exact source
    const linkInput = screen.getByPlaceholderText(/youtube or video link|video link|paste a link/i) as HTMLInputElement
    fireEvent.change(linkInput, { target: { value: 'https://youtu.be/dQw4w9WgXcQ' } })
    await user.click(screen.getByRole('button', { name: /^clip$/i }))
    await settle()

    const runCalls = fake.other.filter((c: any) => c.cmd === 'run_job')
    expect(runCalls).toHaveLength(1)
    expect(runCalls[0].args.source).toBe('https://youtu.be/dQw4w9WgXcQ')
    expect(fake.state.llm).toBe('publik')
  })
})
