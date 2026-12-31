// @vitest-environment jsdom
// Edge-case multi-item lists:
// 1. Two accounts with the exact same name on different platforms (YouTube vs Instagram).
// 2. Very long account names (70+ chars) on 2nd and 3rd rows.
// 3. An account that disappears while its Disconnect or PostingConfirm dialog is open.
import { cleanup, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  header,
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

describe('UX-C Edge-case account lists', () => {
  it('two accounts with the exact same handle on different platforms: actions on the 2nd platform touch only that account id', async () => {
    const { fake, user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts([
          { id: 'same_yt', platform: 'youtube', handle: 'shared_brand', state: 'connected', posting: false },
          { id: 'same_ig', platform: 'instagram', handle: 'shared_brand', state: 'connected', posting: false },
          { id: 'other_tt', platform: 'tiktok', handle: 'third_brand', state: 'connected', posting: false }
        ])(f)
        installStatefulUxBridge(f)
      }
    )

    // 1. PostingConfirmDialog shows both platforms; unticking Instagram leaves YouTube ticked
    await user.click(within(header()!).getByRole('button', { name: 'Start posting bot' }))
    await settle()
    const pd = topDialog()!
    const boxes = within(pd).getAllByRole('checkbox') as HTMLInputElement[]
    expect(boxes).toHaveLength(3)
    const igBox = boxes.find(b => /instagram/i.test(b.closest('label')?.textContent ?? ''))!
    expect(igBox).toBeTruthy()
    await user.click(igBox)
    await press(user, /turn posting on & start/i, pd)

    const confirmIds = fake.of('account-set').map((c: any) => fake.flags(c.args).id)
    expect(confirmIds).toEqual(['same_yt', 'other_tt'])
    expect(confirmIds).not.toContain('same_ig')
    expect(toggle(rowOf('same_yt')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('same_ig')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('other_tt')!).getAttribute('aria-checked')).toBe('true')

    // 2. Toggle Posting switch on the 2nd @shared_brand (Instagram) -> only same_ig changes
    const beforeToggle = fake.of('account-set').length
    await user.click(toggle(rowOf('same_ig')!))
    await settle()
    const cDlg = topDialog()
    if (cDlg && /turn posting on/i.test(text(cDlg))) await press(user, /turn posting on/i, cDlg)

    expect(fake.of('account-set').length).toBe(beforeToggle + 1)
    expect(fake.flags(fake.of('account-set').at(-1).args)).toEqual({
      id: 'same_ig',
      active: 'true',
      posting: 'true'
    })
    expect(toggle(rowOf('same_ig')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('same_yt')!).getAttribute('aria-checked')).toBe('true')

    // 3. Disconnect the 2nd @shared_brand (Instagram) -> YouTube @shared_brand stays intact
    await user.click(within(rowOf('same_ig')!).getByRole('button', { name: /more actions/i }))
    await settle()
    await user.click(screen.getByRole('menuitem', { name: /^disconnect$/i }))
    await settle()
    await press(user, /^disconnect$/i, topDialog()!)

    expect(fake.of('account-remove')).toHaveLength(1)
    expect(fake.flags(fake.of('account-remove')[0].args)).toEqual({ id: 'same_ig' })
    expect(rowOf('same_ig')).toBeNull()
    expect(rowOf('same_yt')).toBeTruthy()
    expect(rowOf('other_tt')).toBeTruthy()
  })

  it('very long account names on 2nd and 3rd rows keep every control usable and send exact ids', async () => {
    const long2 = 'zz_very_long_creator_brand_channel_name_for_testing_row_two_1234567890_end'
    const long3 = 'zz_another_extremely_long_handle_for_third_account_overflow_check_987654321'

    const { fake, user } = await home({}, f => {
      withAccounts([
        { id: 'ln_1', platform: 'youtube', handle: 'zz_short1', state: 'connected', posting: false },
        { id: 'ln_2', platform: 'instagram', handle: long2, state: 'connected', posting: false },
        { id: 'ln_3', platform: 'tiktok', handle: long3, state: 'paused', posting: false },
        { id: 'ln_4', platform: 'youtube', handle: 'zz_short4', state: 'connected', posting: true }
      ])(f)
      installStatefulUxBridge(f)
    })

    expect(rows()).toHaveLength(4)
    expect(text(rowOf('ln_2'))).toContain(long2)
    expect(text(rowOf('ln_3'))).toContain(long3)

    // Toggle posting on long2 (2nd row)
    await user.click(toggle(rowOf('ln_2')!))
    await settle()
    const d = topDialog()
    if (d && /turn posting on/i.test(text(d))) await press(user, /turn posting on/i, d)

    // Resume long3 (3rd row)
    await user.click(within(rowOf('ln_3')!).getByRole('button', { name: /^resume$/i }))
    await settle()

    expect(fake.of('account-set').map((c: any) => fake.flags(c.args))).toEqual([
      { id: 'ln_2', active: 'true', posting: 'true' },
      { id: 'ln_3', active: 'true', posting: 'false' }
    ])

    await user.click(tab('Studio'))
    await settle()
    await user.click(tab('Home'))
    await settle()
    expect(toggle(rowOf('ln_2')!).getAttribute('aria-checked')).toBe('true')
    expect(text(rowOf('ln_3'))).not.toMatch(/paused/i)
    expect(toggle(rowOf('ln_1')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('ln_4')!).getAttribute('aria-checked')).toBe('true')
  })

  it('account disappears while its Disconnect dialog is open: shows honest error without crashing and preserves 1st and 3rd accounts', async () => {
    const { fake, user } = await home({}, f => {
      withAccounts([
        { id: 'gone_1', platform: 'youtube', handle: 'zz_gone1', state: 'connected', posting: false },
        { id: 'gone_2', platform: 'instagram', handle: 'zz_gone2', state: 'connected', posting: true },
        { id: 'gone_3', platform: 'tiktok', handle: 'zz_gone3', state: 'connected', posting: false }
      ])(f)
      installStatefulUxBridge(f)
      f.answers['account-remove'] = (fl: Record<string, string>) => {
        if (fl.id === 'gone_2') {
          return { ok: false, error: 'Account zz_gone2 already removed' }
        }
        return { ok: true }
      }
    })

    // Open Disconnect dialog for 2nd account (gone_2)
    await user.click(within(rowOf('gone_2')!).getByRole('button', { name: /more actions/i }))
    await settle()
    await user.click(screen.getByRole('menuitem', { name: /^disconnect$/i }))
    await settle()
    expect(topDialog()).toBeTruthy()

    // Account disappears from backend while dialog is open
    fake.state.accounts = fake.state.accounts.filter((a: any) => a.id !== 'gone_2')

    // User clicks Disconnect
    await press(user, /^disconnect$/i, topDialog()!)

    expect(fake.of('account-remove')).toHaveLength(1)
    expect(fake.flags(fake.of('account-remove')[0].args)).toEqual({ id: 'gone_2' })
    expect(text(document.body)).toContain('Account zz_gone2 already removed')

    // 1st and 3rd accounts stay intact
    while (topDialog()) {
      await user.keyboard('{Escape}')
      await settle()
    }
    expect(rowOf('gone_1')).toBeTruthy()
    expect(rowOf('gone_3')).toBeTruthy()
  })

  it('account disappears while PostingConfirmDialog is open: stops at missing 2nd account with no bot-start, keeps ticks and reason, and restarting after close sets the rest and starts once', async () => {
    const { fake, user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts([
          { id: 'van_1', platform: 'youtube', handle: 'zz_van1', state: 'connected', posting: false },
          { id: 'van_2', platform: 'instagram', handle: 'zz_van2', state: 'connected', posting: false },
          { id: 'van_3', platform: 'tiktok', handle: 'zz_van3', state: 'connected', posting: false }
        ])(f)
        installStatefulUxBridge(f)
        f.answers['account-set'] = (fl: Record<string, string>) => {
          const a = f.state.accounts.find((x: any) => x.id === fl.id)
          if (!a) return { ok: false, error: `Account ${fl.id} not found` }
          if (fl.posting !== undefined) a.posting = fl.posting === 'true'
          return { ok: true, account: a }
        }
      }
    )

    await user.click(within(header()!).getByRole('button', { name: 'Start posting bot' }))
    await settle()
    expect(within(topDialog()!).getAllByRole('checkbox')).toHaveLength(3)

    // 2nd account disappears from backend while dialog is open
    fake.state.accounts = fake.state.accounts.filter((a: any) => a.id !== 'van_2')

    await press(user, /turn posting on & start/i, topDialog()!)

    // UX76: van_1 succeeds and refreshes state; stops at vanished van_2 with no call for van_3 and no bot-start
    expect(fake.of('account-set').map((c: any) => fake.flags(c.args))).toEqual([
      { id: 'van_1', active: 'true', posting: 'true' }
    ])
    expect(fake.of('bot-start')).toHaveLength(0)

    const openDlg = topDialog()!
    expect(openDlg).toBeTruthy()
    expect((within(openDlg).getAllByRole('checkbox') as HTMLInputElement[]).map(b => b.checked)).toEqual([
      true,
      true,
      true
    ])
    expect(text(openDlg)).toContain('zz_van2')
    expect(text(openDlg)).toContain('is no longer connected')

    expect(rowOf('van_2')).toBeNull()
    expect(toggle(rowOf('van_1')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('van_3')!).getAttribute('aria-checked')).toBe('false')

    // Closing the stale dialog and starting again lists only remaining accounts, sets van_3, and starts bot once
    await user.keyboard('{Escape}')
    await settle()
    await user.click(within(header()!).getByRole('button', { name: 'Start posting bot' }))
    await settle()
    const freshDlg = topDialog()!
    expect(freshDlg).toBeTruthy()
    expect(within(freshDlg).getAllByRole('checkbox')).toHaveLength(2)
    await press(user, /turn posting on & start/i, freshDlg)

    expect(fake.of('account-set').map((c: any) => fake.flags(c.args))).toEqual([
      { id: 'van_1', active: 'true', posting: 'true' },
      { id: 'van_3', active: 'true', posting: 'true' }
    ])
    expect(fake.of('bot-start')).toHaveLength(1)
    expect(topDialog()).toBeUndefined()
    expect(rowOf('van_2')).toBeNull()
    expect(toggle(rowOf('van_1')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('van_3')!).getAttribute('aria-checked')).toBe('true')
  })
})
