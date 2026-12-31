// @vitest-environment jsdom
// UX91: a clip that waits for an account can always leave.
// UX92: hold during the upload (state posting).
import { cleanup, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  atMinutesAgo,
  dialog,
  goTab,
  installUxBBridge,
  makeBaseDesk,
  open,
  settle,
  text,
  withAccounts
} from './ux-b-kit'
import type { RawPost, RawStored } from '../src/desk/types'
import { card, openDetails, openMenu } from './cards'

afterEach(cleanup)

async function openClipsWith(opts: {
  stored?: RawStored[]
  posts?: RawPost[]
  accounts?: any[]
  prepare?: (fake: any) => void
}) {
  const accounts = opts.accounts ?? [
    { id: 'acc_yt', platform: 'youtube', handle: 'zz_yt_chan', state: 'connected', posting: true },
    { id: 'acc_ig', platform: 'instagram', handle: 'zz_ig_chan', state: 'connected', posting: true }
  ]
  const run = await open({}, fake => {
    withAccounts(accounts)(fake)
    fake.state.desk = makeBaseDesk({
      stored_clips: opts.stored ?? [],
      posts: opts.posts ?? [],
      recent_posts: opts.posts ?? [],
      posts_today: {},
      post_plan: accounts.map(a => ({ account: a.id, platform: a.platform, active: true })),
      accounts: accounts.map(a => ({
        account: a.id,
        platform: a.platform,
        handle: a.handle,
        posts: 1,
        views: 500,
        views_read: 1
      }))
    })
    installUxBBridge(fake)
    fake.answers['clip-set'] = (fl: Record<string, string>) => {
      const sc = fake.state.desk?.stored_clips?.find((c: any) => c.clip_id === fl.id)
      if (sc) {
        if (fl.action === 'post_next') {
          sc.state = 'ready'
          sc.why = null
          sc.why_code = null
          if (fl.account && fl.account !== 'any') sc.account = fl.account
          if (fl.account === 'any') sc.account = null
        } else if (fl.action === 'hold') {
          sc.state = 'held'
          sc.why = 'Held by hand.'
        }
      }
      return {
        ok: true,
        clip_id: fl.id,
        action: fl.action,
        account: fl.account ?? sc?.account ?? null,
        state: sc?.state ?? 'ready',
        message: fl.action === 'hold' ? 'Held in time.' : 'Queued.'
      }
    }
    opts.prepare?.(fake)
  })
  await goTab(run.user, 'Clips')
  await settle(60)
  return run
}

/** No Approve and no Retry on the card, in its menu or in its details. */
async function noApproveOrRetry(user: any, title: string) {
  expect(within(card(title)).queryByRole('button', { name: /^(Approve|Retry)$/i })).toBeNull()
  const menu = await openMenu(user, card(title))
  expect(menu.queryByRole('menuitem', { name: /approve|retry/i })).toBeNull()
  await user.keyboard('{Escape}')
  const d = await openDetails(user, title)
  expect(within(d).queryByRole('button', { name: /^Approve$/i })).toBeNull()
  expect(within(d).queryByRole('button', { name: /^Retry$/i })).toBeNull()
  return d
}

describe('UX91 a clip that waits for a removed account can always leave', () => {
  it('reserved_account clip: card warns Choose account, details show accounts + Any account beside Post next (no Approve/Retry), and queues on another account in fewest clicks', async () => {
    const stored: RawStored[] = [
      {
        clip_id: 'clip_res_1',
        title: 'Orphan Account Clip',
        account: 'acc_removed',
        platform: 'youtube',
        state: 'held',
        why: 'Reserved for an account that is no longer connected.',
        why_code: 'reserved_account',
        held_at: atMinutesAgo(20),
        warmup: false,
        editable: true
      }
    ]
    const { fake, user } = await openClipsWith({ stored })

    // the card's one warning line says what is needed
    expect(text(card('Orphan Account Clip'))).toContain('Choose account')

    // Click 1: View details opens the clip
    const d = await noApproveOrRetry(user, 'Orphan Account Clip')

    const select = within(d).getByRole('combobox', { name: 'Choose account' }) as HTMLSelectElement
    const optTexts = [...select.options].map(o => o.textContent?.trim() ?? '')
    const optValues = [...select.options].map(o => o.value)
    expect(optTexts.some(t => /zz_yt_chan/i.test(t))).toBe(true)
    expect(optTexts.some(t => /zz_ig_chan/i.test(t))).toBe(true)
    expect(optTexts.some(t => /any account/i.test(t))).toBe(true)
    expect(optValues).toContain('acc_yt')
    expect(optValues).toContain('acc_ig')
    expect(optValues).toContain('any')

    // Select another account (acc_ig) and click Post next
    await user.selectOptions(select, 'acc_ig')
    await settle(20)
    await user.click(within(d).getByRole('button', { name: /^Post next$/i }))
    await settle(60)

    const calls = fake.of('clip-set')
    expect(calls).toHaveLength(1)
    expect(fake.flags(calls[0].args)).toMatchObject({
      id: 'clip_res_1',
      action: 'post_next',
      account: 'acc_ig'
    })
  })

  it('reserved_account clip: choosing Any account and clicking Post next sends account=any', async () => {
    const stored: RawStored[] = [
      {
        clip_id: 'clip_res_any',
        title: 'Any Account Clip',
        account: 'acc_removed',
        platform: 'youtube',
        state: 'held',
        why: 'Waiting for removed account.',
        why_code: 'reserved_account',
        held_at: atMinutesAgo(15),
        warmup: false
      }
    ]
    const { fake, user } = await openClipsWith({ stored })

    expect(text(card('Any Account Clip'))).toContain('Choose account')
    const d = await openDetails(user, 'Any Account Clip')
    const select = within(d).getByRole('combobox', { name: 'Choose account' }) as HTMLSelectElement
    await user.selectOptions(select, 'any')
    await settle(20)
    await user.click(within(d).getByRole('button', { name: /^Post next$/i }))
    await settle(60)

    const calls = fake.of('clip-set')
    expect(calls).toHaveLength(1)
    expect(fake.flags(calls[0].args)).toMatchObject({
      id: 'clip_res_any',
      action: 'post_next',
      account: 'any'
    })
  })

  it('Post next from the details keeps the account the clip is shown with', async () => {
    const stored: RawStored[] = [
      {
        clip_id: 'clip_keep_acc',
        title: 'Keep Account Clip',
        account: 'acc_ig',
        platform: 'instagram',
        state: 'ready',
        why: null,
        why_code: null,
        warmup: false
      }
    ]
    const { fake, user } = await openClipsWith({ stored })

    const d = await openDetails(user, 'Keep Account Clip')
    await user.click(within(d).getByRole('button', { name: /^Post next$/i }))
    await settle(60)

    const calls = fake.of('clip-set')
    expect(calls).toHaveLength(1)
    const fl = fake.flags(calls[0].args)
    expect(fl.id).toBe('clip_keep_acc')
    expect(fl.action).toBe('post_next')
    if (fl.account !== undefined) {
      expect(fl.account).toBe('acc_ig')
    }
    expect(fake.state.desk.stored_clips[0].account).toBe('acc_ig')
  })

  it('warm-up clip shows no account list beside Post next in its sheet', async () => {
    const stored: RawStored[] = [
      {
        clip_id: 'clip_warmup_1',
        title: 'Warmup Routine Clip',
        account: 'acc_yt',
        platform: 'youtube',
        state: 'held',
        why: 'Waiting for removed account.',
        why_code: 'reserved_account',
        warmup: true
      }
    ]
    const { user } = await openClipsWith({ stored })

    const d = await openDetails(user, 'Warmup Routine Clip')
    expect(d).toBeTruthy()
    expect(within(d).queryByRole('combobox', { name: /post next/i })).toBeNull()
    expect(text(d)).not.toMatch(/any account/i)
  })
})

describe('UX92 hold during the upload (state posting)', () => {
  it('offers Hold for an uploading clip (status pending -> state posting) and shows the bot answer when still in time', async () => {
    const posts: RawPost[] = [
      {
        id: 501,
        clip_id: 'clip_up_row_ok',
        title: 'Uploading Clip Row Ok',
        account: 'acc_yt',
        platform: 'youtube',
        status: 'pending',
        tried_at: atMinutesAgo(1)
      }
    ]
    const { fake, user } = await openClipsWith({
      posts,
      prepare: f => {
        f.answers['clip-set'] = (fl: Record<string, string>) => ({
          ok: true,
          clip_id: fl.id,
          action: 'hold',
          state: 'held',
          message: 'Upload stopped in time and clip is now held.'
        })
      }
    })

    const d = await openDetails(user, 'Uploading Clip Row Ok')
    const holdBtn = within(d).getByRole('button', { name: /^Hold$/i })
    await user.click(holdBtn)
    await settle(60)

    expect(fake.of('clip-set')).toHaveLength(1)
    expect(fake.flags(fake.of('clip-set')[0].args)).toMatchObject({
      id: 'clip_up_row_ok',
      action: 'hold'
    })
    expect(text(document.body)).toContain('Upload stopped in time and clip is now held.')
  })

  it('shows the bot refusal answer when Hold is too late', async () => {
    const posts: RawPost[] = [
      {
        id: 502,
        clip_id: 'clip_up_row_late',
        title: 'Uploading Clip Row Late',
        account: 'acc_yt',
        platform: 'youtube',
        status: 'pending',
        tried_at: atMinutesAgo(1)
      }
    ]
    const { fake, user } = await openClipsWith({
      posts,
      prepare: f => {
        f.answers['clip-set'] = () => ({
          ok: false,
          code: 'too_late',
          error: 'Too late to hold: upload already reached YouTube.'
        })
      }
    })

    const d = await openDetails(user, 'Uploading Clip Row Late')
    await user.click(within(d).getByRole('button', { name: /^Hold$/i }))
    await settle(60)

    expect(fake.of('clip-set')).toHaveLength(1)
    expect(text(document.body)).toContain('Too late to hold: upload already reached YouTube.')
  })

  it('offers Hold in the sheet for an uploading clip and shows both too-late and in-time bot answers', async () => {
    let attempt = 0
    const posts: RawPost[] = [
      {
        id: 503,
        clip_id: 'clip_up_sheet',
        title: 'Uploading Clip Sheet',
        account: 'acc_ig',
        platform: 'instagram',
        status: 'pending',
        tried_at: atMinutesAgo(1)
      }
    ]
    const { fake, user } = await openClipsWith({
      posts,
      prepare: f => {
        f.answers['clip-set'] = (fl: Record<string, string>) => {
          attempt += 1
          if (attempt === 1) {
            return {
              ok: false,
              code: 'too_late',
              error: 'Upload step cannot be interrupted right now.'
            }
          }
          return {
            ok: true,
            clip_id: fl.id,
            action: 'hold',
            state: 'held',
            message: 'Clip held before Instagram publish.'
          }
        }
      }
    })

    const d = await openDetails(user, 'Uploading Clip Sheet')
    expect(d).toBeTruthy()
    await user.click(within(d).getByRole('button', { name: /^Hold$/i }))
    await settle(60)
    expect(text(d)).toContain('Upload step cannot be interrupted right now.')

    await user.click(within(d).getByRole('button', { name: /^Hold$/i }))
    await settle(60)
    expect(fake.of('clip-set')).toHaveLength(2)
    expect(text(document.body)).toContain('Clip held before Instagram publish.')
  })
})
