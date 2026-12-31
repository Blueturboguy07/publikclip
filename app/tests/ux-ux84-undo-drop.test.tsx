// @vitest-environment jsdom
// UX84: Undo a drop on the rendered Clips screen.
// Covers:
// 1. Open a clip, Drop, Undo -> verifies bridge verbs/args and what the person reads ("Dropped", "Undo", back as it was).
// 2. Refused Drop -> shows plain refusal, Undo is NOT offered.
// 3. Refused Undo (not_dropped, file_missing) -> shown in plain words, does not falsely claim restored, sensible Undo state.
// 4. Two different clips one after the other -> Undo is strictly scoped to the dropped clip and sends the right clip id.
// 5. Undo NOT offered after Hold, Approve, Retry, or Post next.
// 6. Double click on Undo -> only one clip-set --action undo_drop sent while in flight.
import { cleanup, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  atMinutesAgo,
  deferred,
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
import { openDetails, openMenu } from './cards'

afterEach(cleanup)

async function openClips(opts: {
  stored?: RawStored[]
  posts?: RawPost[]
  prepare?: (fake: any) => void
} = {}) {
  const stored: RawStored[] = opts.stored ?? [
    { clip_id: 'c_ready', title: 'Alpha Ready Clip', account: 'acc1', platform: 'youtube', state: 'ready' },
    { clip_id: 'c_ready2', title: 'Beta Second Clip', account: 'acc1', platform: 'youtube', state: 'ready' },
    { clip_id: 'c_held', title: 'Gamma Held Clip', account: 'acc1', platform: 'youtube', state: 'held' }
  ]
  const posts: RawPost[] = opts.posts ?? [
    {
      id: 1,
      clip_id: 'c_failed',
      title: 'Delta Failed Clip',
      account: 'acc1',
      platform: 'youtube',
      status: 'failed',
      tried_at: atMinutesAgo(15),
      error: 'Upload timed out'
    }
  ]

  const run = await open({}, fake => {
    withAccounts([
      { id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }
    ])(fake)
    fake.state.desk = makeBaseDesk({ stored_clips: stored, posts })
    installUxBBridge(fake, { jobs: [], jobResults: {}, editContexts: {}, captions: {} })
    fake.answers['clip-set'] = (fl: Record<string, string>) => ({
      ok: true,
      id: fl.id,
      action: fl.action
    })
    opts.prepare?.(fake)
  })

  await goTab(run.user, 'Clips')
  await settle(60)
  return run
}

async function openSheet(user: any, rowTitle: string): Promise<HTMLElement> {
  await openDetails(user, rowTitle)
  await settle(60)
  const d = dialog()
  expect(d, 'Expected clip detail sheet dialog to open').toBeTruthy()
  return d!
}

/** Drop as a person does it: the dialog's three dots, "Drop...", then the confirmation. */
async function drop(user: any, d: HTMLElement) {
  const menu = await openMenu(user, d)
  await user.click(menu.getByRole('menuitem', { name: 'Drop...' }))
  await settle(20)
  await user.click(within(within(d).getByRole('group', { name: 'Drop clip' })).getByRole('button', { name: /^drop$/i }))
  await settle(60)
}

function clipSetCalls(fake: any) {
  return fake.of('clip-set').map((c: any) => fake.flags(c.args))
}

describe('UX84: Undo a drop on the Clips screen', () => {
  it('Drop succeeds -> sheet says Dropped and offers Undo next to it -> Undo sends clip-set --action undo_drop and says clip is back as it was', async () => {
    const { fake, user } = await openClips()
    const d = await openSheet(user, 'Alpha Ready Clip')

    expect(within(d).queryByRole('button', { name: /^undo$/i })).toBeNull()

    // choosing "Drop..." only asks; "Cancel" sends nothing
    const menu = await openMenu(user, d)
    await user.click(menu.getByRole('menuitem', { name: 'Drop...' }))
    await settle(20)
    expect(clipSetCalls(fake)).toEqual([])
    await user.click(within(within(d).getByRole('group', { name: 'Drop clip' })).getByRole('button', { name: /^cancel$/i }))
    await settle(20)
    expect(clipSetCalls(fake)).toEqual([])

    await drop(user, d)

    expect(clipSetCalls(fake)).toEqual([{ id: 'c_ready', action: 'drop' }])
    expect(text(d)).toMatch(/dropped/i)
    const undoBtn = within(d).getByRole('button', { name: /^undo$/i })
    expect(undoBtn).toBeTruthy()

    await user.click(undoBtn)
    await settle(60)

    expect(clipSetCalls(fake)).toEqual([
      { id: 'c_ready', action: 'drop' },
      { id: 'c_ready', action: 'undo_drop' }
    ])
    expect(text(d)).toMatch(/back as it was|restored|back/i)
    expect(within(d).queryByRole('button', { name: /^undo$/i })).toBeNull()
  })

  it('refused Drop shows the refusal in plain words and never offers Undo', async () => {
    const { fake, user } = await openClips({
      prepare: fake => {
        fake.answers['clip-set'] = () => ({
          ok: false,
          code: 'post_in_progress',
          error: 'This clip is already being posted.'
        })
      }
    })
    const d = await openSheet(user, 'Alpha Ready Clip')

    await drop(user, d)

    expect(clipSetCalls(fake)).toEqual([{ id: 'c_ready', action: 'drop' }])
    expect(text(d)).toContain('This clip is already being posted.')
    expect(within(d).queryByRole('button', { name: /^undo$/i })).toBeNull()
  })

  it.each([
    {
      code: 'not_dropped',
      error: 'This clip was not dropped, so there is nothing to undo.'
    },
    {
      code: 'file_missing',
      error: 'The clip file is gone and cannot be brought back.'
    }
  ])(
    'refused Undo ($code) shows the reason in plain words, does not say back as it was, and keeps Undo behaviour sensible',
    async ({ code, error }) => {
      const { fake, user } = await openClips({
        prepare: fake => {
          fake.answers['clip-set'] = (fl: Record<string, string>) => {
            if (fl.action === 'drop') return { ok: true, id: fl.id, action: 'drop' }
            return { ok: false, code, error }
          }
        }
      })
      const d = await openSheet(user, 'Alpha Ready Clip')

      await drop(user, d)
      const undoBtn = within(d).getByRole('button', { name: /^undo$/i })

      await user.click(undoBtn)
      await settle(60)

      expect(clipSetCalls(fake)).toEqual([
        { id: 'c_ready', action: 'drop' },
        { id: 'c_ready', action: 'undo_drop' }
      ])
      expect(text(d)).toContain(error)
      expect(text(d)).not.toMatch(/back as it was/i)
      // For terminal undo refusals (not_dropped / file_missing), Undo should not remain offering a doomed retry
      expect(within(d).queryByRole('button', { name: /^undo$/i })).toBeNull()
    }
  )

  it('two different clips one after the other: Undo never bleeds from clip 1 to clip 2 and sends the right clip id', async () => {
    const { fake, user } = await openClips()

    // Drop clip 1 -> Dropped + Undo offered
    const d1 = await openSheet(user, 'Alpha Ready Clip')
    await drop(user, d1)
    expect(text(d1)).toMatch(/dropped/i)
    expect(within(d1).getByRole('button', { name: /^undo$/i })).toBeTruthy()

    // Close clip 1 and open clip 2 -> Undo must NOT be offered for clip 2
    await user.keyboard('{Escape}')
    await settle(60)
    const d2 = await openSheet(user, 'Beta Second Clip')
    expect(within(d2).queryByRole('button', { name: /^undo$/i })).toBeNull()

    // Drop clip 2 -> Undo sends undo_drop specifically for c_ready2
    await drop(user, d2)
    expect(text(d2)).toMatch(/dropped/i)
    await user.click(within(d2).getByRole('button', { name: /^undo$/i }))
    await settle(60)

    expect(clipSetCalls(fake)).toEqual([
      { id: 'c_ready', action: 'drop' },
      { id: 'c_ready2', action: 'drop' },
      { id: 'c_ready2', action: 'undo_drop' }
    ])
    expect(text(d2)).toMatch(/back as it was|restored|back/i)
    expect(within(d2).queryByRole('button', { name: /^undo$/i })).toBeNull()
  })

  it.each([
    { rowTitle: 'Alpha Ready Clip', clipId: 'c_ready', button: /^hold$/i, action: 'hold' },
    { rowTitle: 'Gamma Held Clip', clipId: 'c_held', button: /^approve$/i, action: 'approve' },
    { rowTitle: 'Delta Failed Clip', clipId: 'c_failed', button: /^retry$/i, action: 'retry' },
    { rowTitle: 'Alpha Ready Clip', clipId: 'c_ready', button: /^post next$/i, action: 'post_next' }
  ])(
    'Undo is NOT offered after $action',
    async ({ rowTitle, clipId, button, action }) => {
      const { fake, user } = await openClips()
      const d = await openSheet(user, rowTitle)

      await user.click(within(d).getByRole('button', { name: button }))
      await settle(60)

      const calls = clipSetCalls(fake)
      expect(calls.length).toBe(1)
      expect(calls[0].id).toBe(clipId)
      expect(calls[0].action).toBe(action)
      expect(within(d).queryByRole('button', { name: /^undo$/i })).toBeNull()
    }
  )

  it('double click on Undo while in flight sends only one undo_drop call', async () => {
    const gate = deferred<any>()
    const { fake, user } = await openClips({
      prepare: fake => {
        fake.answers['clip-set'] = (fl: Record<string, string>) => {
          if (fl.action === 'drop') return { ok: true, id: fl.id, action: 'drop' }
          if (fl.action === 'undo_drop') return gate.promise
          return { ok: true }
        }
      }
    })
    const d = await openSheet(user, 'Alpha Ready Clip')
    await drop(user, d)

    const undoBtn = within(d).getByRole('button', { name: /^undo$/i }) as HTMLButtonElement
    await user.dblClick(undoBtn)
    await settle(20)

    expect(
      clipSetCalls(fake).filter((c: any) => c.action === 'undo_drop'),
      'Double click on Undo must only send one undo_drop call'
    ).toHaveLength(1)

    gate.resolve({ ok: true, id: 'c_ready', action: 'undo_drop' })
    await settle(60)
    expect(text(d)).toMatch(/back as it was|restored|back/i)
    expect(within(d).queryByRole('button', { name: /^undo$/i })).toBeNull()
  })
})
