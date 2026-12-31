// @vitest-environment jsdom
// Multi-item bot start and Needs you tests with 4 to 5 mixed accounts:
// 1. Start posting bot (UX74, UX76, UX90) where none, one (3rd), two (1st and last), or all are refused:
//    - In a mixed list, running accounts start ticked and paused accounts start unticked (UX90).
//    - Paused accounts left unticked receive zero account-set calls and stay paused after start.
//    - First refused account stops further writes and prevents bot-start.
//    - Dialog stays open with ticks kept and shows the refused account and reason.
//    - Second press after the refusal is gone sets only the remaining accounts and starts once.
//    - Accounts left unchecked stay as they are and receive zero calls.
// 2. Needs you with multiple items: clicking the 2nd or 3rd item targets only that account's id.
import { cleanup, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  header,
  home,
  installStatefulUxBridge,
  press,
  rowOf,
  settle,
  text,
  toggle,
  topDialog,
  withAccounts
} from './ux-c-kit'

afterEach(cleanup)

function fiveMixedAccounts() {
  return [
    { id: 'acc_1', platform: 'youtube' as const, handle: 'zz_first_yt', state: 'connected' as const, posting: false },
    { id: 'acc_2', platform: 'instagram' as const, handle: 'zz_second_ig', state: 'paused' as const, posting: false },
    { id: 'acc_3', platform: 'tiktok' as const, handle: 'zz_third_tt', state: 'connected' as const, posting: false },
    { id: 'acc_4', platform: 'youtube' as const, handle: 'zz_fourth_yt', state: 'connected' as const, posting: false },
    { id: 'acc_5', platform: 'instagram' as const, handle: 'zz_last_ig', state: 'paused' as const, posting: false }
  ]
}

function installSelectiveAccountSet(f: any, refusals: Record<string, string>) {
  f.answers['account-set'] = (fl: Record<string, string>) => {
    const reason = refusals[fl.id]
    if (reason) {
      return { ok: false, error: reason }
    }
    const a = f.state.accounts.find((x: any) => x.id === fl.id)
    if (a) {
      if (fl.posting !== undefined) a.posting = fl.posting === 'true'
      if (fl.active !== undefined) {
        a.active = fl.active === 'true'
        a.state = a.active ? 'connected' : 'paused'
      }
    }
    return { ok: true, account: a }
  }
}

describe('UX-C Multi-item Start posting bot (3 to 5 mixed accounts)', () => {
  it('none refused (4 checked, 3rd unchecked): enables the 4 checked accounts, sends 0 calls for unchecked 3rd, and starts bot once', async () => {
    const { fake, user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts(fiveMixedAccounts())(f)
        installStatefulUxBridge(f)
        installSelectiveAccountSet(f, {})
      }
    )

    await user.click(within(header()!).getByRole('button', { name: 'Start posting bot' }))
    await settle()
    const d = topDialog()!
    const boxes = within(d).getAllByRole('checkbox') as HTMLInputElement[]
    expect(boxes).toHaveLength(5)
    // UX90: running accounts start ticked; paused accounts (acc_2, acc_5) start unticked in a mixed list
    expect(boxes.map(b => b.checked)).toEqual([true, false, true, true, false])

    // Tick the two paused accounts by hand and leave 3rd account (acc_3) unchecked
    await user.click(boxes[1])
    await user.click(boxes[4])
    await user.click(boxes[2])
    expect(boxes.map(b => b.checked)).toEqual([true, true, false, true, true])

    await press(user, /turn posting on & start/i, d)

    const sentIds = fake.of('account-set').map((c: any) => fake.flags(c.args).id)
    expect(sentIds).toEqual(['acc_1', 'acc_2', 'acc_4', 'acc_5'])
    expect(sentIds).not.toContain('acc_3')
    expect(fake.of('bot-start')).toHaveLength(1)

    expect(toggle(rowOf('acc_1')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_2')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_3')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_4')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_5')!).getAttribute('aria-checked')).toBe('true')
  })

  it('one refused (3rd of 4 checked, 5th unchecked): stops at 3rd with no bot-start, keeps ticks and reason, and second press after refusal clears sets the rest and starts once', async () => {
    const refusals: Record<string, string> = {
      acc_3: 'TikTok verification code expired'
    }
    const { fake, user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts(fiveMixedAccounts())(f)
        installStatefulUxBridge(f)
        installSelectiveAccountSet(f, refusals)
      }
    )

    await user.click(within(header()!).getByRole('button', { name: 'Start posting bot' }))
    await settle()
    const d = topDialog()!
    const boxes = within(d).getAllByRole('checkbox') as HTMLInputElement[]
    // UX90: running accounts start ticked; paused accounts (acc_2, acc_5) start unticked
    expect(boxes.map(b => b.checked)).toEqual([true, false, true, true, false])
    // Tick paused 2nd account by hand; leave paused 5th account unticked
    await user.click(boxes[1])
    expect(boxes.map(b => b.checked)).toEqual([true, true, true, true, false])
    await press(user, /turn posting on & start/i, d)

    // UX76: stops at first refusal (acc_3), no call for acc_4 or unchecked acc_5, no bot-start
    expect(fake.of('account-set').map((c: any) => fake.flags(c.args))).toEqual([
      { id: 'acc_1', active: 'true', posting: 'true' },
      { id: 'acc_2', active: 'true', posting: 'true' },
      { id: 'acc_3', active: 'true', posting: 'true' }
    ])
    expect(fake.of('bot-start')).toHaveLength(0)

    // Dialog stays open, ticks kept, refused account and reason shown
    const openDlg = topDialog()!
    expect(openDlg).toBeTruthy()
    expect((within(openDlg).getAllByRole('checkbox') as HTMLInputElement[]).map(b => b.checked)).toEqual([
      true,
      true,
      true,
      true,
      false
    ])
    expect(text(openDlg)).toContain('zz_third_tt')
    expect(text(openDlg)).toContain('TikTok verification code expired')

    expect(toggle(rowOf('acc_1')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_2')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_3')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_4')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_5')!).getAttribute('aria-checked')).toBe('false')

    // Second press after refusal is gone sets only the remaining accounts (acc_3, acc_4) and starts once
    delete refusals.acc_3
    await press(user, /turn posting on & start/i, openDlg)

    expect(fake.of('account-set').map((c: any) => fake.flags(c.args))).toEqual([
      { id: 'acc_1', active: 'true', posting: 'true' },
      { id: 'acc_2', active: 'true', posting: 'true' },
      { id: 'acc_3', active: 'true', posting: 'true' },
      { id: 'acc_3', active: 'true', posting: 'true' },
      { id: 'acc_4', active: 'true', posting: 'true' }
    ])
    const actions = fake.calls.filter((c: any) => c.verb === 'account-set' || c.verb === 'bot-start')
    expect(actions.map((c: any) => c.verb)).toEqual([
      'account-set',
      'account-set',
      'account-set',
      'account-set',
      'account-set',
      'bot-start'
    ])
    expect(fake.of('bot-start')).toHaveLength(1)
    expect(topDialog()).toBeUndefined()

    expect(toggle(rowOf('acc_1')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_2')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_3')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_4')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_5')!).getAttribute('aria-checked')).toBe('false')
  })

  it('two refused (first and last of 4 checked, 3rd unchecked): stops at 1st then at last with no bot-start, keeps ticks and reasons, and starts once after refusals clear', async () => {
    const refusals: Record<string, string> = {
      acc_1: 'YouTube upload quota exceeded',
      acc_5: 'Instagram checkpoint required'
    }
    const { fake, user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts(fiveMixedAccounts())(f)
        installStatefulUxBridge(f)
        installSelectiveAccountSet(f, refusals)
      }
    )

    await user.click(within(header()!).getByRole('button', { name: 'Start posting bot' }))
    await settle()
    const d = topDialog()!
    const boxes = within(d).getAllByRole('checkbox') as HTMLInputElement[]
    // UX90: running accounts start ticked; paused accounts (acc_2, acc_5) start unticked
    expect(boxes.map(b => b.checked)).toEqual([true, false, true, true, false])
    // Tick paused 2nd and 5th accounts by hand and uncheck middle (3rd) account
    await user.click(boxes[1])
    await user.click(boxes[4])
    await user.click(boxes[2])
    expect(boxes.map(b => b.checked)).toEqual([true, true, false, true, true])
    await press(user, /turn posting on & start/i, d)

    // Press 1 stops at acc_1: zero calls after acc_1, no bot-start, ticks kept, reason shown
    expect(fake.of('account-set').map((c: any) => fake.flags(c.args))).toEqual([
      { id: 'acc_1', active: 'true', posting: 'true' }
    ])
    expect(fake.of('bot-start')).toHaveLength(0)
    expect(topDialog()).toBeTruthy()
    expect((within(topDialog()!).getAllByRole('checkbox') as HTMLInputElement[]).map(b => b.checked)).toEqual([
      true,
      true,
      false,
      true,
      true
    ])
    expect(text(topDialog()!)).toContain('zz_first_yt')
    expect(text(topDialog()!)).toContain('YouTube upload quota exceeded')
    expect(toggle(rowOf('acc_1')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_2')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_3')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_4')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_5')!).getAttribute('aria-checked')).toBe('false')

    // Clear 1st refusal; press 2 enables acc_1, acc_2, acc_4, skips unchecked acc_3, and stops at acc_5
    delete refusals.acc_1
    await press(user, /turn posting on & start/i, topDialog()!)

    expect(fake.of('account-set').map((c: any) => fake.flags(c.args).id)).toEqual([
      'acc_1',
      'acc_1',
      'acc_2',
      'acc_4',
      'acc_5'
    ])
    expect(fake.of('bot-start')).toHaveLength(0)
    expect(topDialog()).toBeTruthy()
    expect((within(topDialog()!).getAllByRole('checkbox') as HTMLInputElement[]).map(b => b.checked)).toEqual([
      true,
      true,
      false,
      true,
      true
    ])
    expect(text(topDialog()!)).toContain('zz_last_ig')
    expect(text(topDialog()!)).toContain('Instagram checkpoint required')
    expect(toggle(rowOf('acc_1')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_2')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_3')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_4')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_5')!).getAttribute('aria-checked')).toBe('false')

    // Clear last refusal; next press sets only acc_5 and starts bot once
    delete refusals.acc_5
    await press(user, /turn posting on & start/i, topDialog()!)

    expect(fake.of('account-set').map((c: any) => fake.flags(c.args))).toEqual([
      { id: 'acc_1', active: 'true', posting: 'true' },
      { id: 'acc_1', active: 'true', posting: 'true' },
      { id: 'acc_2', active: 'true', posting: 'true' },
      { id: 'acc_4', active: 'true', posting: 'true' },
      { id: 'acc_5', active: 'true', posting: 'true' },
      { id: 'acc_5', active: 'true', posting: 'true' }
    ])
    expect(fake.of('bot-start')).toHaveLength(1)
    expect(topDialog()).toBeUndefined()
    expect(toggle(rowOf('acc_1')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_2')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_3')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_4')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_5')!).getAttribute('aria-checked')).toBe('true')
  })

  it('all refused (3 checked, 2nd unchecked): stops at each refusal in order with no bot-start, keeps ticks and reasons, and starts once after refusals clear', async () => {
    const refusals: Record<string, string> = {
      acc_a: 'Reason alpha for yt',
      acc_c: 'Reason beta for tt',
      acc_d: 'Reason gamma for paused yt'
    }
    const { fake, user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts([
          { id: 'acc_a', platform: 'youtube', handle: 'zz_ref_a', state: 'connected', posting: false },
          { id: 'acc_b', platform: 'instagram', handle: 'zz_uncheck_b', state: 'connected', posting: false },
          { id: 'acc_c', platform: 'tiktok', handle: 'zz_ref_c', state: 'connected', posting: false },
          { id: 'acc_d', platform: 'youtube', handle: 'zz_ref_d', state: 'paused', posting: false }
        ])(f)
        installStatefulUxBridge(f)
        installSelectiveAccountSet(f, refusals)
      }
    )

    await user.click(within(header()!).getByRole('button', { name: 'Start posting bot' }))
    await settle()
    const d = topDialog()!
    const boxes = within(d).getAllByRole('checkbox') as HTMLInputElement[]
    expect(boxes).toHaveLength(4)
    // UX90: running accounts start ticked; paused 4th account (acc_d) starts unticked
    expect(boxes.map(b => b.checked)).toEqual([true, true, true, false])
    // Uncheck 2nd account and tick paused 4th account by hand
    await user.click(boxes[1])
    await user.click(boxes[3])
    expect(boxes.map(b => b.checked)).toEqual([true, false, true, true])
    await press(user, /turn posting on & start/i, d)

    // Press 1: stops at acc_a, no calls after, no bot-start, ticks kept, reason shown
    expect(fake.of('account-set').map((c: any) => fake.flags(c.args).id)).toEqual(['acc_a'])
    expect(fake.of('bot-start')).toHaveLength(0)
    expect((within(topDialog()!).getAllByRole('checkbox') as HTMLInputElement[]).map(b => b.checked)).toEqual([
      true,
      false,
      true,
      true
    ])
    expect(text(topDialog()!)).toContain('zz_ref_a')
    expect(text(topDialog()!)).toContain('Reason alpha for yt')
    expect(toggle(rowOf('acc_a')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_b')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_c')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_d')!).getAttribute('aria-checked')).toBe('false')

    // Clear acc_a; press 2 sets acc_a, skips unchecked acc_b, stops at acc_c
    delete refusals.acc_a
    await press(user, /turn posting on & start/i, topDialog()!)
    expect(fake.of('account-set').map((c: any) => fake.flags(c.args).id)).toEqual(['acc_a', 'acc_a', 'acc_c'])
    expect(fake.of('bot-start')).toHaveLength(0)
    expect((within(topDialog()!).getAllByRole('checkbox') as HTMLInputElement[]).map(b => b.checked)).toEqual([
      true,
      false,
      true,
      true
    ])
    expect(text(topDialog()!)).toContain('zz_ref_c')
    expect(text(topDialog()!)).toContain('Reason beta for tt')

    // Clear acc_c; press 3 sets acc_c, stops at acc_d
    delete refusals.acc_c
    await press(user, /turn posting on & start/i, topDialog()!)
    expect(fake.of('account-set').map((c: any) => fake.flags(c.args).id)).toEqual([
      'acc_a',
      'acc_a',
      'acc_c',
      'acc_c',
      'acc_d'
    ])
    expect(fake.of('bot-start')).toHaveLength(0)
    expect((within(topDialog()!).getAllByRole('checkbox') as HTMLInputElement[]).map(b => b.checked)).toEqual([
      true,
      false,
      true,
      true
    ])
    expect(text(topDialog()!)).toContain('zz_ref_d')
    expect(text(topDialog()!)).toContain('Reason gamma for paused yt')

    // Clear acc_d; final press sets acc_d, never touches unchecked acc_b, and starts bot once
    delete refusals.acc_d
    await press(user, /turn posting on & start/i, topDialog()!)
    expect(fake.of('account-set').map((c: any) => fake.flags(c.args))).toEqual([
      { id: 'acc_a', active: 'true', posting: 'true' },
      { id: 'acc_a', active: 'true', posting: 'true' },
      { id: 'acc_c', active: 'true', posting: 'true' },
      { id: 'acc_c', active: 'true', posting: 'true' },
      { id: 'acc_d', active: 'true', posting: 'true' },
      { id: 'acc_d', active: 'true', posting: 'true' }
    ])
    expect(fake.of('account-set').map((c: any) => fake.flags(c.args).id)).not.toContain('acc_b')
    expect(fake.of('bot-start')).toHaveLength(1)
    expect(topDialog()).toBeUndefined()

    expect(toggle(rowOf('acc_a')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_b')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_c')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_d')!).getAttribute('aria-checked')).toBe('true')
  })

  it('paused accounts left unticked in a mixed list (UX90): get zero account-set calls and stay paused after start', async () => {
    const accounts = fiveMixedAccounts().map(a =>
      a.id === 'acc_5' ? { ...a, posting: true } : a
    )
    const { fake, user } = await home(
      { bot: { installed: true, running: false, pid: null, posting_on: false } },
      f => {
        withAccounts(accounts)(f)
        installStatefulUxBridge(f)
        installSelectiveAccountSet(f, {})
      }
    )

    await user.click(within(header()!).getByRole('button', { name: 'Start posting bot' }))
    await settle()
    const d = topDialog()!
    const boxes = within(d).getAllByRole('checkbox') as HTMLInputElement[]
    expect(boxes).toHaveLength(5)
    // UX90: paused accounts (acc_2 and acc_5) start unticked in a mixed list
    expect(boxes.map(b => b.checked)).toEqual([true, false, true, true, false])

    // Confirm without ticking either paused account
    await press(user, /turn posting on & start/i, d)

    expect(fake.of('account-set').map((c: any) => fake.flags(c.args))).toEqual([
      { id: 'acc_1', active: 'true', posting: 'true' },
      { id: 'acc_3', active: 'true', posting: 'true' },
      { id: 'acc_4', active: 'true', posting: 'true' }
    ])
    const sentIds = fake.of('account-set').map((c: any) => fake.flags(c.args).id)
    expect(sentIds).not.toContain('acc_2')
    expect(sentIds).not.toContain('acc_5')
    expect(fake.of('bot-start')).toHaveLength(1)
    expect(topDialog()).toBeUndefined()

    // Both paused accounts remain paused and unchanged in backend state and on screen
    const storedAcc2 = fake.state.accounts.find((a: any) => a.id === 'acc_2')
    const storedAcc5 = fake.state.accounts.find((a: any) => a.id === 'acc_5')
    expect(storedAcc2).toMatchObject({ active: false, state: 'paused', posting: false })
    expect(storedAcc5).toMatchObject({ active: false, state: 'paused', posting: true })

    expect(text(rowOf('acc_2')!)).toContain('Paused')
    expect(text(rowOf('acc_5')!)).toContain('Paused')
    expect(toggle(rowOf('acc_1')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_2')!).getAttribute('aria-checked')).toBe('false')
    expect(toggle(rowOf('acc_3')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_4')!).getAttribute('aria-checked')).toBe('true')
    expect(toggle(rowOf('acc_5')!).getAttribute('aria-checked')).toBe('true')
  })
})

describe('UX-C Multi-item Needs you list', () => {
  it('with 4 accounts needing attention, clicking actions on the 2nd and last Needs you items sends only those exact account ids', async () => {
    const { fake, user } = await home(
      {
        bot: { installed: true, running: true, pid: 4040, posting_on: true },
        desk: {
          time: new Date().toISOString(),
          loop: { alive: true },
          paused: false,
          blocks: [
            { account: 'ny_1', kind: 'challenge', detail: 'Captcha 1' },
            { account: 'ny_2', kind: 'challenge', detail: 'Captcha 2' },
            { account: 'ny_3', kind: 'challenge', detail: 'Captcha 3' }
          ],
          needs_you: [],
          muted: [],
          posts: [],
          recent_posts: [],
          post_plan: [],
          accounts: [
            { account: 'ny_1', platform: 'youtube', handle: 'zz_ny_blk1', posts: 1, views: 100 },
            { account: 'ny_2', platform: 'instagram', handle: 'zz_ny_blk2', posts: 1, views: 200 },
            { account: 'ny_3', platform: 'tiktok', handle: 'zz_ny_blk3', posts: 1, views: 300 },
            { account: 'ny_4', platform: 'youtube', handle: 'zz_ny_re2', posts: 1, views: 400 }
          ]
        }
      },
      f => {
        withAccounts([
          { id: 'ny_1', platform: 'youtube', handle: 'zz_ny_blk1', state: 'blocked', state_why: 'Captcha 1', posting: true },
          { id: 'ny_2', platform: 'instagram', handle: 'zz_ny_blk2', state: 'blocked', state_why: 'Captcha 2', posting: true },
          { id: 'ny_3', platform: 'tiktok', handle: 'zz_ny_blk3', state: 'blocked', state_why: 'Captcha 3', posting: true },
          { id: 'ny_4', platform: 'youtube', handle: 'zz_ny_re2', state: 'sign_in_again', posting: false }
        ])(f)
        installStatefulUxBridge(f)
      }
    )

    const main = document.querySelector('main')!
    const needsHeading = within(main).getByRole('heading', { name: /needs you/i })
    const getItems = () => [...(needsHeading.parentElement?.querySelector('ul') ?? main).querySelectorAll('li')]
    expect(getItems().length).toBeGreaterThanOrEqual(3)

    // Click "I cleared this" on the 2nd blocked item (ny_2)
    const blk2Item = getItems().find(li => text(li).includes('zz_ny_blk2'))
    expect(blk2Item, 'Needs you item for zz_ny_blk2 missing').toBeTruthy()
    await user.click(within(blk2Item!).getByRole('button', { name: /i cleared this/i }))
    await settle()

    expect(fake.of('account-resume')).toHaveLength(1)
    expect(fake.flags(fake.of('account-resume')[0].args)).toEqual({ id: 'ny_2' })

    // Click "I cleared this" on the 3rd (last) blocked item (ny_3)
    const blk3Item = getItems().find(li => text(li).includes('zz_ny_blk3'))
    expect(blk3Item, 'Needs you item for zz_ny_blk3 missing').toBeTruthy()
    await user.click(within(blk3Item!).getByRole('button', { name: /i cleared this/i }))
    await settle()

    expect(fake.of('account-resume')).toHaveLength(2)
    expect(fake.flags(fake.of('account-resume')[1].args)).toEqual({ id: 'ny_3' })
    // 1st item (ny_1) was never touched
    expect(fake.of('account-resume').map((c: any) => fake.flags(c.args).id)).not.toContain('ny_1')
  })
})
