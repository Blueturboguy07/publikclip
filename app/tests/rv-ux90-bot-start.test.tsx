// @vitest-environment jsdom
// UX90: the start names everyone who would post.
// Covers the full table of account states (connected, paused, not_connected, blocked,
// sign_in_again, wrong_account), posting on and off, and 1, 2, and 3 accounts,
// verifying the dialog list, default ticks, and exact bot calls written after Start.
import { cleanup, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  dialog,
  header,
  home,
  installStatefulUxBridge,
  press,
  settle,
  text,
  topDialog,
  withAccounts
} from './ux-c-kit'

afterEach(cleanup)

type AccState = 'connected' | 'paused' | 'not_connected' | 'blocked' | 'sign_in_again' | 'wrong_account'

interface AccSpec {
  id: string
  platform: 'youtube' | 'instagram' | 'tiktok'
  handle: string
  state: AccState
  posting: boolean
}

async function openHomeWith(accounts: AccSpec[], postingOn = false) {
  return home(
    { bot: { installed: true, running: false, pid: null, posting_on: postingOn } },
    f => {
      withAccounts(accounts)(f)
      installStatefulUxBridge(f)
    }
  )
}

function startBtn() {
  return within(header()!).queryByRole('button', { name: 'Start posting bot' })
}

function dialogCheckboxFor(d: HTMLElement, handle: string): HTMLInputElement | null {
  const boxes = within(d).queryAllByRole('checkbox') as HTMLInputElement[]
  for (const box of boxes) {
    const label = box.closest('label') ?? box.parentElement
    if (label && text(label).includes(handle)) return box
  }
  return null
}

function callIndexOf(fake: any, verb: string, predicate?: (fl: Record<string, string>) => boolean): number {
  return fake.calls.findIndex((c: any) => {
    if (c.verb !== verb) return false
    return predicate ? predicate(fake.flags(c.args)) : true
  })
}

function accountSetFlagsFor(fake: any, id: string): Record<string, string>[] {
  return fake
    .of('account-set')
    .map((c: any) => fake.flags(c.args))
    .filter((fl: Record<string, string>) => fl.id === id)
}

describe('UX90 single-account table (all 6 states x posting off and on)', () => {
  it('1 connected account (posting off): asks with box ticked, then writes account-set posting=true before bot-start', async () => {
    const { fake, user } = await openHomeWith([
      { id: 'a1', platform: 'youtube', handle: 'zz_one_conn_off', state: 'connected', posting: false }
    ])
    const btn = startBtn()
    expect(btn).toBeTruthy()
    await user.click(btn!)
    await settle()

    const d = topDialog()!
    expect(d).toBeTruthy()
    const box = dialogCheckboxFor(d, 'zz_one_conn_off')
    expect(box).toBeTruthy()
    expect(box!.checked).toBe(true)
    expect(fake.of('bot-start')).toHaveLength(0)

    await press(user, /start/i, d)
    const sets = accountSetFlagsFor(fake, 'a1')
    expect(sets.some(fl => fl.posting === 'true')).toBe(true)
    const setIdx = callIndexOf(fake, 'account-set', fl => fl.id === 'a1' && fl.posting === 'true')
    const startIdx = callIndexOf(fake, 'bot-start')
    expect(startIdx).toBeGreaterThan(setIdx)
    expect(fake.of('bot-start')).toHaveLength(1)
  })

  it('1 connected account (posting on): already confirmed so Start starts the bot without enabling any unnamed account', async () => {
    const { fake, user } = await openHomeWith(
      [{ id: 'a1', platform: 'youtube', handle: 'zz_one_conn_on', state: 'connected', posting: true }],
      true
    )
    const btn = startBtn()
    expect(btn).toBeTruthy()
    await user.click(btn!)
    await settle()

    const d = topDialog()
    if (d) {
      const box = dialogCheckboxFor(d, 'zz_one_conn_on')
      expect(box).toBeTruthy()
      expect(box!.checked).toBe(true)
      await press(user, /start/i, d)
    }
    expect(fake.of('bot-start')).toHaveLength(1)
  })

  it('1 paused account (posting off): all accounts are paused so box starts ticked; confirming enables it and starts bot', async () => {
    const { fake, user } = await openHomeWith([
      { id: 'a1', platform: 'instagram', handle: 'zz_one_paused_off', state: 'paused', posting: false }
    ])
    const btn = startBtn()
    expect(btn).toBeTruthy()
    await user.click(btn!)
    await settle()

    const d = topDialog()!
    expect(d).toBeTruthy()
    const box = dialogCheckboxFor(d, 'zz_one_paused_off')
    expect(box).toBeTruthy()
    expect(box!.checked).toBe(true)

    await press(user, /start/i, d)
    const sets = accountSetFlagsFor(fake, 'a1')
    expect(sets.some(fl => fl.posting === 'true')).toBe(true)
    expect(sets.some(fl => fl.active === 'true')).toBe(true)
    expect(fake.of('bot-start')).toHaveLength(1)
  })

  it('1 paused account (posting on): when asking, box starts ticked because all listed accounts are paused', async () => {
    const { fake, user } = await openHomeWith(
      [{ id: 'a1', platform: 'instagram', handle: 'zz_one_paused_on', state: 'paused', posting: true }],
      false
    )
    const btn = startBtn()
    expect(btn).toBeTruthy()
    await user.click(btn!)
    await settle()

    const d = topDialog()!
    expect(d).toBeTruthy()
    const box = dialogCheckboxFor(d, 'zz_one_paused_on')
    expect(box).toBeTruthy()
    expect(box!.checked).toBe(true)

    await press(user, /start/i, d)
    expect(fake.of('bot-start')).toHaveLength(1)
  })

  it.each<AccState>(['not_connected', 'blocked', 'sign_in_again', 'wrong_account'])(
    '1 %s account (posting off): Start posting bot is not offered',
    async state => {
      await openHomeWith([
        { id: 'a1', platform: 'tiktok', handle: `zz_one_${state}_off`, state, posting: false }
      ])
      expect(startBtn()).toBeNull()
    }
  )

  it('1 wrong_account (posting on): Start posting bot is not offered and wrong account never starts', async () => {
    const { fake } = await openHomeWith(
      [{ id: 'a1', platform: 'youtube', handle: 'zz_one_wrong_on', state: 'wrong_account', posting: true }],
      false
    )
    expect(startBtn()).toBeNull()
    expect(fake.of('bot-start')).toHaveLength(0)
  })

  it.each<AccState>(['not_connected', 'blocked', 'sign_in_again'])(
    '1 %s account (posting on): never starts an unnamed account silently',
    async state => {
      const { fake, user } = await openHomeWith(
        [{ id: 'a1', platform: 'youtube', handle: `zz_one_${state}_on`, state, posting: true }],
        false
      )
      const btn = startBtn()
      if (!btn) {
        expect(fake.of('bot-start')).toHaveLength(0)
        return
      }
      await user.click(btn)
      await settle()
      const d = topDialog()
      expect(d, `1 ${state} account with posting on must ask first if Start is shown`).toBeTruthy()
      const box = dialogCheckboxFor(d!, `zz_one_${state}_on`)
      expect(box).toBeTruthy()
      expect(box!.checked).toBe(true)
    }
  )
})

describe('UX90 two-account table (connected, paused, not_connected, blocked, sign_in_again, wrong_account)', () => {
  it('connected (off) + paused (off): both listed, connected ticked, paused unticked; empty paused box is not changed', async () => {
    const { fake, user } = await openHomeWith([
      { id: 'c1', platform: 'youtube', handle: 'zz_two_conn', state: 'connected', posting: false },
      { id: 'p1', platform: 'instagram', handle: 'zz_two_paused', state: 'paused', posting: false }
    ])
    await user.click(startBtn()!)
    await settle()

    const d = topDialog()!
    const boxes = within(d).getAllByRole('checkbox') as HTMLInputElement[]
    expect(boxes).toHaveLength(2)
    expect(dialogCheckboxFor(d, 'zz_two_conn')!.checked).toBe(true)
    expect(dialogCheckboxFor(d, 'zz_two_paused')!.checked).toBe(false)

    // Leave paused box empty and confirm
    await press(user, /start/i, d)
    expect(accountSetFlagsFor(fake, 'c1').some(fl => fl.posting === 'true')).toBe(true)
    expect(accountSetFlagsFor(fake, 'p1')).toHaveLength(0)
    expect(fake.of('bot-start')).toHaveLength(1)
  })

  it('paused (off) + paused (off): all paused so both start ticked; unticking one leaves that paused account unchanged', async () => {
    const { fake, user } = await openHomeWith([
      { id: 'p1', platform: 'youtube', handle: 'zz_two_p1', state: 'paused', posting: false },
      { id: 'p2', platform: 'tiktok', handle: 'zz_two_p2', state: 'paused', posting: false }
    ])
    await user.click(startBtn()!)
    await settle()

    const d = topDialog()!
    const b1 = dialogCheckboxFor(d, 'zz_two_p1')!
    const b2 = dialogCheckboxFor(d, 'zz_two_p2')!
    expect(b1.checked).toBe(true)
    expect(b2.checked).toBe(true)

    await user.click(b2)
    expect(b2.checked).toBe(false)
    await press(user, /start/i, d)

    expect(accountSetFlagsFor(fake, 'p1').some(fl => fl.posting === 'true' && fl.active === 'true')).toBe(true)
    expect(accountSetFlagsFor(fake, 'p2')).toHaveLength(0)
    expect(fake.of('bot-start')).toHaveLength(1)
  })

  it.each<AccState>(['not_connected', 'blocked', 'sign_in_again', 'wrong_account'])(
    'connected (off) + %s (off): only connected is listed',
    async otherState => {
      const { fake, user } = await openHomeWith([
        { id: 'c1', platform: 'youtube', handle: 'zz_pair_conn', state: 'connected', posting: false },
        { id: 'o1', platform: 'instagram', handle: `zz_pair_${otherState}`, state: otherState, posting: false }
      ])
      await user.click(startBtn()!)
      await settle()

      const d = topDialog()!
      expect(dialogCheckboxFor(d, 'zz_pair_conn')!.checked).toBe(true)
      expect(dialogCheckboxFor(d, `zz_pair_${otherState}`)).toBeNull()
      expect(text(d)).not.toContain(`zz_pair_${otherState}`)

      await press(user, /start/i, d)
      expect(accountSetFlagsFor(fake, 'c1').some(fl => fl.posting === 'true')).toBe(true)
      expect(accountSetFlagsFor(fake, 'o1')).toHaveLength(0)
      expect(fake.of('bot-start')).toHaveLength(1)
    }
  )

  it.each<AccState>(['not_connected', 'blocked', 'sign_in_again'])(
    'connected (off) + %s (posting on): both are named and ticked; unticking the running %s turns its posting off BEFORE bot-start',
    async otherState => {
      const { fake, user } = await openHomeWith([
        { id: 'c1', platform: 'youtube', handle: 'zz_onpair_conn', state: 'connected', posting: false },
        { id: 'o1', platform: 'instagram', handle: `zz_onpair_${otherState}`, state: otherState, posting: true }
      ])
      await user.click(startBtn()!)
      await settle()

      const d = topDialog()!
      expect(d, `Start must ask when ${otherState} has posting on alongside connected off`).toBeTruthy()
      const bConn = dialogCheckboxFor(d, 'zz_onpair_conn')
      const bOther = dialogCheckboxFor(d, `zz_onpair_${otherState}`)
      expect(bConn).toBeTruthy()
      expect(bOther).toBeTruthy()
      expect(bConn!.checked).toBe(true)
      expect(bOther!.checked).toBe(true)

      // Untick the running account and confirm
      await user.click(bOther!)
      expect(bOther!.checked).toBe(false)
      await press(user, /start/i, d)

      const offIdx = callIndexOf(fake, 'account-set', fl => fl.id === 'o1' && fl.posting === 'false')
      const onIdx = callIndexOf(fake, 'account-set', fl => fl.id === 'c1' && fl.posting === 'true')
      const startIdx = callIndexOf(fake, 'bot-start')
      expect(offIdx, `expected posting=false for unticked running ${otherState}`).toBeGreaterThanOrEqual(0)
      expect(onIdx).toBeGreaterThanOrEqual(0)
      expect(startIdx).toBeGreaterThan(offIdx)
      expect(startIdx).toBeGreaterThan(onIdx)
      expect(fake.of('bot-start')).toHaveLength(1)
    }
  )

  it('connected (off) + wrong_account (posting on): wrong_account is NEVER in the list', async () => {
    const { fake, user } = await openHomeWith([
      { id: 'c1', platform: 'youtube', handle: 'zz_w_conn', state: 'connected', posting: false },
      { id: 'w1', platform: 'tiktok', handle: 'zz_w_wrong', state: 'wrong_account', posting: true }
    ])
    await user.click(startBtn()!)
    await settle()

    const d = topDialog()!
    expect(dialogCheckboxFor(d, 'zz_w_conn')!.checked).toBe(true)
    expect(dialogCheckboxFor(d, 'zz_w_wrong')).toBeNull()
    expect(text(d)).not.toContain('zz_w_wrong')

    await press(user, /start/i, d)
    expect(accountSetFlagsFor(fake, 'w1').some(fl => fl.posting === 'true')).toBe(false)
    expect(fake.of('bot-start')).toHaveLength(1)
  })

  it('connected (posting on) + connected (posting off) when asking: unticking the running one turns its posting off before bot-start', async () => {
    const { fake, user } = await openHomeWith(
      [
        { id: 'r1', platform: 'youtube', handle: 'zz_run_on', state: 'connected', posting: true },
        { id: 'r2', platform: 'instagram', handle: 'zz_run_off', state: 'connected', posting: false }
      ],
      false
    )
    await user.click(startBtn()!)
    await settle()

    const d = topDialog()!
    const b1 = dialogCheckboxFor(d, 'zz_run_on')!
    const b2 = dialogCheckboxFor(d, 'zz_run_off')!
    expect(b1.checked).toBe(true)
    expect(b2.checked).toBe(true)

    await user.click(b1)
    expect(b1.checked).toBe(false)
    await press(user, /start/i, d)

    const offIdx = callIndexOf(fake, 'account-set', fl => fl.id === 'r1' && fl.posting === 'false')
    const onIdx = callIndexOf(fake, 'account-set', fl => fl.id === 'r2' && fl.posting === 'true')
    const startIdx = callIndexOf(fake, 'bot-start')
    expect(offIdx).toBeGreaterThanOrEqual(0)
    expect(onIdx).toBeGreaterThanOrEqual(0)
    expect(startIdx).toBeGreaterThan(offIdx)
    expect(startIdx).toBeGreaterThan(onIdx)
    expect(fake.of('bot-start')).toHaveLength(1)
  })
})

describe('UX90 three-account table (mixed states, all paused, and wrong account exclusion)', () => {
  it('connected (off) + paused (off) + blocked (on): names all 3, connected & blocked ticked, paused unticked; unticked blocked turned off, empty paused untouched', async () => {
    const { fake, user } = await openHomeWith([
      { id: 'c1', platform: 'youtube', handle: 'zz_tri_conn', state: 'connected', posting: false },
      { id: 'p1', platform: 'instagram', handle: 'zz_tri_paused', state: 'paused', posting: false },
      { id: 'b1', platform: 'tiktok', handle: 'zz_tri_blocked', state: 'blocked', posting: true }
    ])
    await user.click(startBtn()!)
    await settle()

    const d = topDialog()!
    const bConn = dialogCheckboxFor(d, 'zz_tri_conn')!
    const bPaused = dialogCheckboxFor(d, 'zz_tri_paused')!
    const bBlocked = dialogCheckboxFor(d, 'zz_tri_blocked')!
    expect(bConn.checked).toBe(true)
    expect(bPaused.checked).toBe(false)
    expect(bBlocked.checked).toBe(true)

    await user.click(bBlocked)
    await press(user, /start/i, d)

    const onIdx = callIndexOf(fake, 'account-set', fl => fl.id === 'c1' && fl.posting === 'true')
    const offIdx = callIndexOf(fake, 'account-set', fl => fl.id === 'b1' && fl.posting === 'false')
    const startIdx = callIndexOf(fake, 'bot-start')
    expect(onIdx).toBeGreaterThanOrEqual(0)
    expect(offIdx).toBeGreaterThanOrEqual(0)
    expect(accountSetFlagsFor(fake, 'p1')).toHaveLength(0)
    expect(startIdx).toBeGreaterThan(onIdx)
    expect(startIdx).toBeGreaterThan(offIdx)
    expect(fake.of('bot-start')).toHaveLength(1)
  })

  it('not_connected (on) + sign_in_again (on) + wrong_account (on) with connected? No: connected (off) + sign_in_again (on) + wrong_account (on)', async () => {
    const { fake, user } = await openHomeWith([
      { id: 'c1', platform: 'youtube', handle: 'zz_mix_conn', state: 'connected', posting: false },
      { id: 's1', platform: 'instagram', handle: 'zz_mix_signout', state: 'sign_in_again', posting: true },
      { id: 'w1', platform: 'tiktok', handle: 'zz_mix_wrong', state: 'wrong_account', posting: true }
    ])
    await user.click(startBtn()!)
    await settle()

    const d = topDialog()!
    expect(within(d).getAllByRole('checkbox')).toHaveLength(2)
    expect(dialogCheckboxFor(d, 'zz_mix_conn')!.checked).toBe(true)
    expect(dialogCheckboxFor(d, 'zz_mix_signout')!.checked).toBe(true)
    expect(dialogCheckboxFor(d, 'zz_mix_wrong')).toBeNull()
    expect(text(d)).not.toContain('zz_mix_wrong')

    await user.click(dialogCheckboxFor(d, 'zz_mix_signout')!)
    await press(user, /start/i, d)

    const offIdx = callIndexOf(fake, 'account-set', fl => fl.id === 's1' && fl.posting === 'false')
    const onIdx = callIndexOf(fake, 'account-set', fl => fl.id === 'c1' && fl.posting === 'true')
    const startIdx = callIndexOf(fake, 'bot-start')
    expect(offIdx).toBeGreaterThanOrEqual(0)
    expect(onIdx).toBeGreaterThanOrEqual(0)
    expect(startIdx).toBeGreaterThan(offIdx)
    expect(startIdx).toBeGreaterThan(onIdx)
    expect(accountSetFlagsFor(fake, 'w1').some(fl => fl.posting === 'true')).toBe(false)
    expect(fake.of('bot-start')).toHaveLength(1)
  })

  it('3 accounts: not_connected (on) + paused (off) + connected (off) -> ticking paused enables it, unticking not_connected turns it off before bot-start', async () => {
    const { fake, user } = await openHomeWith([
      { id: 'n1', platform: 'youtube', handle: 'zz_m3_nc', state: 'not_connected', posting: true },
      { id: 'p1', platform: 'instagram', handle: 'zz_m3_paused', state: 'paused', posting: false },
      { id: 'c1', platform: 'tiktok', handle: 'zz_m3_conn', state: 'connected', posting: false }
    ])
    await user.click(startBtn()!)
    await settle()

    const d = topDialog()!
    const bNc = dialogCheckboxFor(d, 'zz_m3_nc')!
    const bPaused = dialogCheckboxFor(d, 'zz_m3_paused')!
    const bConn = dialogCheckboxFor(d, 'zz_m3_conn')!
    expect(bNc.checked).toBe(true)
    expect(bPaused.checked).toBe(false)
    expect(bConn.checked).toBe(true)

    await user.click(bNc)
    await user.click(bPaused)
    await press(user, /start/i, d)

    const offNc = callIndexOf(fake, 'account-set', fl => fl.id === 'n1' && fl.posting === 'false')
    const onPaused = callIndexOf(fake, 'account-set', fl => fl.id === 'p1' && fl.posting === 'true')
    const onConn = callIndexOf(fake, 'account-set', fl => fl.id === 'c1' && fl.posting === 'true')
    const startIdx = callIndexOf(fake, 'bot-start')
    expect(offNc).toBeGreaterThanOrEqual(0)
    expect(onPaused).toBeGreaterThanOrEqual(0)
    expect(onConn).toBeGreaterThanOrEqual(0)
    expect(startIdx).toBeGreaterThan(offNc)
    expect(startIdx).toBeGreaterThan(onPaused)
    expect(startIdx).toBeGreaterThan(onConn)
    expect(fake.of('bot-start')).toHaveLength(1)
  })

  it('3 paused accounts (all posting off): all 3 start ticked; unticking 2nd leaves 2nd unchanged and enables 1st & 3rd', async () => {
    const { fake, user } = await openHomeWith([
      { id: 'p1', platform: 'youtube', handle: 'zz_3p_one', state: 'paused', posting: false },
      { id: 'p2', platform: 'instagram', handle: 'zz_3p_two', state: 'paused', posting: false },
      { id: 'p3', platform: 'tiktok', handle: 'zz_3p_three', state: 'paused', posting: false }
    ])
    await user.click(startBtn()!)
    await settle()

    const d = topDialog()!
    const b1 = dialogCheckboxFor(d, 'zz_3p_one')!
    const b2 = dialogCheckboxFor(d, 'zz_3p_two')!
    const b3 = dialogCheckboxFor(d, 'zz_3p_three')!
    expect([b1.checked, b2.checked, b3.checked]).toEqual([true, true, true])

    await user.click(b2)
    await press(user, /start/i, d)

    expect(accountSetFlagsFor(fake, 'p1').some(fl => fl.posting === 'true' && fl.active === 'true')).toBe(true)
    expect(accountSetFlagsFor(fake, 'p2')).toHaveLength(0)
    expect(accountSetFlagsFor(fake, 'p3').some(fl => fl.posting === 'true' && fl.active === 'true')).toBe(true)
    expect(fake.of('bot-start')).toHaveLength(1)
  })

  it('3 accounts: connected (on) + blocked (on) + paused (off) with bot.posting_on=false still names everyone who would post', async () => {
    const { fake, user } = await openHomeWith([
      { id: 'c1', platform: 'youtube', handle: 'zz_k_conn', state: 'connected', posting: true },
      { id: 'b1', platform: 'instagram', handle: 'zz_k_blk', state: 'blocked', posting: true },
      { id: 'p1', platform: 'tiktok', handle: 'zz_k_paused', state: 'paused', posting: false }
    ])
    await user.click(startBtn()!)
    await settle()

    const d = topDialog()!
    expect(dialogCheckboxFor(d, 'zz_k_conn')!.checked).toBe(true)
    expect(dialogCheckboxFor(d, 'zz_k_blk')!.checked).toBe(true)
    expect(dialogCheckboxFor(d, 'zz_k_paused')!.checked).toBe(false)

    // Cancel starts nothing
    await user.keyboard('{Escape}')
    await settle()
    expect(dialog()).toBeNull()
    expect(fake.of('bot-start')).toHaveLength(0)
    expect(fake.of('account-set')).toHaveLength(0)
  })
})
