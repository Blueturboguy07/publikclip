// @vitest-environment jsdom
// Multi-account row operations on 2nd, 3rd, and last accounts (4 to 5 mixed accounts):
// - Pause, resume, disconnect, reconnect (Sign in again), posting switch, and "I cleared this"
// - Only that account's id is sent, only that row changes, all neighbours stay intact.
// - Two rows clicked one after the other with slow answers returning in reverse order.
import { cleanup, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  deferred,
  home,
  installStatefulUxBridge,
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

async function bounceScreen(user: any, via = 'Studio') {
  await user.click(tab(via))
  await settle()
  await user.click(tab('Home'))
  await settle()
}

describe('UX-C Multi-account row actions target only the 2nd, 3rd, or last account', () => {
  it('Pause on 2nd account and Resume on 3rd account send only their exact ids and change only those rows', async () => {
    const { fake, user } = await home({}, f => {
      withAccounts([
        { id: 'op_1', platform: 'youtube', handle: 'zz_op1', state: 'connected', posting: false },
        { id: 'op_2', platform: 'instagram', handle: 'zz_op2', state: 'connected', posting: true },
        { id: 'op_3', platform: 'tiktok', handle: 'zz_op3', state: 'paused', posting: false },
        { id: 'op_4', platform: 'youtube', handle: 'zz_op4', state: 'paused', posting: true },
        { id: 'op_5', platform: 'instagram', handle: 'zz_op5', state: 'connected', posting: false }
      ])(f)
      installStatefulUxBridge(f)
    })

    // Pause 2nd account (op_2)
    await user.click(within(rowOf('op_2')!).getByRole('button', { name: /more actions/i }))
    await settle()
    await user.click(screen.getByRole('menuitem', { name: /^pause$/i }))
    await settle()

    expect(fake.of('account-set')).toHaveLength(1)
    expect(fake.flags(fake.of('account-set')[0].args)).toEqual({ id: 'op_2', active: 'false', posting: 'true' })

    // Resume 3rd account (op_3)
    await user.click(within(rowOf('op_3')!).getByRole('button', { name: /^resume$/i }))
    await settle()

    expect(fake.of('account-set')).toHaveLength(2)
    expect(fake.flags(fake.of('account-set')[1].args)).toEqual({ id: 'op_3', active: 'true', posting: 'false' })

    await bounceScreen(user, 'Clips')

    expect(text(rowOf('op_1'))).not.toMatch(/paused/i)
    expect(toggle(rowOf('op_1')!).getAttribute('aria-checked')).toBe('false')

    expect(text(rowOf('op_2'))).toMatch(/paused/i)
    expect(toggle(rowOf('op_2')!).getAttribute('aria-checked')).toBe('true')

    expect(text(rowOf('op_3'))).not.toMatch(/paused/i)
    expect(toggle(rowOf('op_3')!).getAttribute('aria-checked')).toBe('false')

    expect(text(rowOf('op_4'))).toMatch(/paused/i)
    expect(toggle(rowOf('op_4')!).getAttribute('aria-checked')).toBe('true')

    expect(text(rowOf('op_5'))).not.toMatch(/paused/i)
    expect(toggle(rowOf('op_5')!).getAttribute('aria-checked')).toBe('false')
  })

  it('Disconnect on 3rd account and then last account sends only those exact ids and leaves remaining rows intact', async () => {
    const { fake, user } = await home({}, f => {
      withAccounts([
        { id: 'dc_1', platform: 'youtube', handle: 'zz_dc1', state: 'connected', posting: false },
        { id: 'dc_2', platform: 'instagram', handle: 'zz_dc2', state: 'connected', posting: true },
        { id: 'dc_3', platform: 'tiktok', handle: 'zz_dc3', state: 'connected', posting: false },
        { id: 'dc_4', platform: 'youtube', handle: 'zz_dc4', state: 'paused', posting: true },
        { id: 'dc_5', platform: 'instagram', handle: 'zz_dc5', state: 'connected', posting: false }
      ])(f)
      installStatefulUxBridge(f)
    })

    // Disconnect 3rd (dc_3)
    await user.click(within(rowOf('dc_3')!).getByRole('button', { name: /more actions/i }))
    await settle()
    await user.click(screen.getByRole('menuitem', { name: /^disconnect$/i }))
    await settle()
    await press(user, /^disconnect$/i, topDialog()!)

    expect(fake.of('account-remove')).toHaveLength(1)
    expect(fake.flags(fake.of('account-remove')[0].args)).toEqual({ id: 'dc_3' })
    expect(rowOf('dc_3')).toBeNull()
    expect(rows()).toHaveLength(4)

    // Disconnect last (dc_5) with purge checked
    await user.click(within(rowOf('dc_5')!).getByRole('button', { name: /more actions/i }))
    await settle()
    await user.click(screen.getByRole('menuitem', { name: /^disconnect$/i }))
    await settle()
    await user.click(within(topDialog()!).getByRole('checkbox'))
    await press(user, /^disconnect$/i, topDialog()!)

    expect(fake.of('account-remove')).toHaveLength(2)
    expect(fake.flags(fake.of('account-remove')[1].args)).toEqual({ id: 'dc_5', purge: true })

    await bounceScreen(user, 'Campaigns')
    expect(rows()).toHaveLength(3)
    expect(rowOf('dc_1')).toBeTruthy()
    expect(rowOf('dc_2')).toBeTruthy()
    expect(rowOf('dc_4')).toBeTruthy()
    expect(rowOf('dc_3')).toBeNull()
    expect(rowOf('dc_5')).toBeNull()
    expect(toggle(rowOf('dc_2')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('dc_4')!).getAttribute('aria-checked')).toBe('true')
  })

  it('Reconnect (Sign in again) on 3rd account and "I cleared this" on 2nd and 3rd blocked accounts send only those exact ids', async () => {
    const { fake, user } = await home({}, f => {
      withAccounts([
        { id: 'cl_1', platform: 'youtube', handle: 'zz_cl1', state: 'blocked', state_why: 'Block 1', posting: true },
        { id: 'cl_2', platform: 'instagram', handle: 'zz_cl2', state: 'blocked', state_why: 'Block 2', posting: true },
        { id: 'cl_3', platform: 'tiktok', handle: 'zz_cl3', state: 'blocked', state_why: 'Block 3', posting: false },
        { id: 'cl_4', platform: 'youtube', handle: 'zz_cl4', state: 'sign_in_again', posting: false },
        { id: 'cl_5', platform: 'instagram', handle: 'zz_cl5', state: 'sign_in_again', posting: false }
      ])(f)
      installStatefulUxBridge(f)
    })

    // "I cleared this" on 2nd blocked row (cl_2)
    await user.click(within(rowOf('cl_2')!).getByRole('button', { name: /more actions/i }))
    await settle()
    await user.click(screen.getByRole('menuitem', { name: /i cleared this/i }))
    await settle()
    expect(fake.of('account-resume')).toHaveLength(1)
    expect(fake.flags(fake.of('account-resume')[0].args)).toEqual({ id: 'cl_2' })

    // "I cleared this" on 3rd blocked row (cl_3)
    await user.click(within(rowOf('cl_3')!).getByRole('button', { name: /more actions/i }))
    await settle()
    await user.click(screen.getByRole('menuitem', { name: /i cleared this/i }))
    await settle()
    expect(fake.of('account-resume')).toHaveLength(2)
    expect(fake.flags(fake.of('account-resume')[1].args)).toEqual({ id: 'cl_3' })

    // Sign in again on 5th row (2nd sign_in_again row, cl_5)
    await user.click(within(rowOf('cl_5')!).getByRole('button', { name: /sign in again/i }))
    await settle()
    expect(fake.of('account-signin-start')).toHaveLength(1)
    expect(fake.flags(fake.of('account-signin-start')[0].args)).toEqual({ id: 'cl_5', platform: 'instagram' })
    while (topDialog()) {
      await user.keyboard('{Escape}')
      await settle()
    }
    // 1st blocked row (cl_1) was never touched
    expect(fake.of('account-resume').map((c: any) => fake.flags(c.args).id)).not.toContain('cl_1')
  })

  it('Posting switch on 2nd and last accounts sends only their ids and leaves 1st, 3rd, and 4th untouched', async () => {
    const { fake, user } = await home({}, f => {
      withAccounts([
        { id: 'sw_1', platform: 'youtube', handle: 'zz_sw1', state: 'connected', posting: false },
        { id: 'sw_2', platform: 'instagram', handle: 'zz_sw2', state: 'connected', posting: false },
        { id: 'sw_3', platform: 'tiktok', handle: 'zz_sw3', state: 'connected', posting: true },
        { id: 'sw_4', platform: 'youtube', handle: 'zz_sw4', state: 'connected', posting: false },
        { id: 'sw_5', platform: 'instagram', handle: 'zz_sw5', state: 'connected', posting: true }
      ])(f)
      installStatefulUxBridge(f)
    })

    // Turn posting ON on 2nd (sw_2)
    await user.click(toggle(rowOf('sw_2')!))
    await settle()
    const d = topDialog()
    if (d && /turn posting on/i.test(text(d))) await press(user, /turn posting on/i, d)

    // Turn posting OFF on last (sw_5)
    await user.click(toggle(rowOf('sw_5')!))
    await settle()

    expect(fake.of('account-set').map((c: any) => fake.flags(c.args))).toEqual([
      { id: 'sw_2', active: 'true', posting: 'true' },
      { id: 'sw_5', active: 'true', posting: 'false' }
    ])

    await bounceScreen(user, 'Appeals')
    expect(toggle(rowOf('sw_1')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('sw_2')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('sw_3')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('sw_4')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('sw_5')!).getAttribute('aria-checked')).toBe('false')
  })

  it('Out-of-order slow answers: clicking 2nd then 4th account where 4th resolves first and 2nd resolves second keeps every row accurate', async () => {
    const p2 = deferred<any>()
    const p4 = deferred<any>()

    const { fake, user } = await home({}, f => {
      withAccounts([
        { id: 'oo_1', platform: 'youtube', handle: 'zz_oo1', state: 'connected', posting: true },
        { id: 'oo_2', platform: 'instagram', handle: 'zz_oo2', state: 'connected', posting: true },
        { id: 'oo_3', platform: 'tiktok', handle: 'zz_oo3', state: 'connected', posting: true },
        { id: 'oo_4', platform: 'youtube', handle: 'zz_oo4', state: 'connected', posting: true }
      ])(f)
      installStatefulUxBridge(f)
      f.answers['account-set'] = (fl: Record<string, string>) => {
        if (fl.id === 'oo_2') return p2.promise
        if (fl.id === 'oo_4') return p4.promise
        return { ok: true }
      }
    })

    // Click 2nd account OFF (pending p2)
    await user.click(toggle(rowOf('oo_2')!))
    // Immediately click 4th account OFF (pending p4)
    await user.click(toggle(rowOf('oo_4')!))

    expect(fake.of('account-set').map((c: any) => fake.flags(c.args).id)).toEqual(['oo_2', 'oo_4'])

    // Resolve 4th FIRST (accepted -> oo_4 becomes posting: false)
    const a4 = fake.state.accounts.find((x: any) => x.id === 'oo_4')
    a4.posting = false
    p4.resolve({ ok: true, account: a4 })
    await settle()

    // Resolve 2nd SECOND (refused -> oo_2 stays posting: true with its own error)
    p2.resolve({ ok: false, error: 'oo_2 slow refusal' })
    await settle()

    expect(toggle(rowOf('oo_1')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('oo_2')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('oo_3')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('oo_4')!).getAttribute('aria-checked')).toBe('false')
    expect(text(document.body)).toContain('oo_2 slow refusal')
  })
})
