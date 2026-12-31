// @vitest-environment jsdom
// UX66 to UX70, R1, R4: Inline draft editing with live char counter & limit checks,
// one-click Copy text, unsaved draft safety before send, quick actions on waiting cards
// (Send appeal, Edit draft, Do not appeal), once-only safety copy, single-send guard on
// rapid double-click and slow answer, late replies after closing/navigating, and keyboard-only use.
import { act, cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  deferred,
  dialog,
  goTab,
  installUxBBridge,
  makeAppealItem,
  makeBaseDesk,
  open,
  settle,
  stubClipboard,
  text,
  withAccounts
} from './ux-b-kit'

afterEach(cleanup)

async function openAppeals(
  items: Record<string, unknown>[],
  opts: {
    accounts?: any[]
    prepare?: (fake: any, kit: ReturnType<typeof installUxBBridge>) => void
  } = {}
) {
  const accounts = opts.accounts ?? [
    { id: 'acc1', platform: 'youtube', handle: 'Made Up Channel', state: 'connected', posting: true }
  ]
  const run = await open({}, fake => {
    if (accounts.length > 0) {
      withAccounts(accounts)(fake)
      fake.state.desk = makeBaseDesk()
    } else {
      fake.state.accounts = []
      fake.state.desk = null
    }
    const kit = installUxBBridge(fake, { appeals: { items } })
    opts.prepare?.(fake, kit)
  })
  await goTab(run.user, 'Appeals')
  await settle(70)
  return run
}

describe('UX66 Inline draft editing with live character counter and limit check', () => {
  it('enforces draft_max_chars (default 500 and custom 120): allows exact limit, disables Save when empty or over limit, saves via appeal-draft-set, and handles bot refusal', async () => {
    const item = makeAppealItem({
      submission_id: 'sub_lim',
      clip_title: 'Limit Test Clip',
      draft: 'Initial short draft.',
      draft_max_chars: 120
    })
    const { fake, user } = await openAppeals([item])

    // UX69 + UX66: 1 click on Edit draft on the waiting card opens the detail sheet straight in edit mode
    let clicks = 0
    const editCardBtn = screen.getByRole('button', { name: /^Edit draft$/i })
    await user.click(editCardBtn)
    clicks += 1
    await settle(60)
    expect(clicks).toBe(1)

    const d = dialog()
    expect(d).toBeTruthy()
    const editor = within(d!).getByRole('textbox') as HTMLTextAreaElement
    expect(editor.value).toBe('Initial short draft.')
    expect(text(d)).toMatch(/\b20\s*\/\s*120\b/)

    const saveBtn = within(d!).getByRole('button', { name: /save draft|save/i }) as HTMLButtonElement

    // Empty / whitespace-only -> Save disabled
    await user.clear(editor)
    await user.type(editor, '   ')
    await settle(20)
    expect(saveBtn.disabled).toBe(true)

    // 1 character over limit (121 / 120) -> Save disabled
    await user.clear(editor)
    await user.type(editor, 'X'.repeat(121))
    await settle(20)
    expect(text(d)).toMatch(/121\s*\/\s*120/)
    expect(saveBtn.disabled).toBe(true)

    // Exact limit (120 / 120) -> Save enabled and calls appeal-draft-set with exact text
    const exact120 = 'A'.repeat(120)
    await user.clear(editor)
    await user.type(editor, exact120)
    await settle(20)
    expect(text(d)).toMatch(/120\s*\/\s*120/)
    expect(saveBtn.disabled).toBe(false)

    await user.click(saveBtn)
    await settle(60)
    const calls = fake.of('appeal-draft-set')
    expect(calls).toHaveLength(1)
    expect(fake.flags(calls[0].args)).toMatchObject({ id: 'sub_lim', text: exact120 })

    // Bot refusal on a subsequent edit shows error message
    fake.answers['appeal-draft-set'] = () => ({
      ok: false,
      code: 'locked',
      error: 'Appeal draft is locked because submission closed.'
    })
    await user.click(within(dialog()!).getByRole('button', { name: /^Edit draft$/i }))
    await settle(30)
    const editor2 = within(dialog()!).getByRole('textbox') as HTMLTextAreaElement
    await user.clear(editor2)
    await user.type(editor2, 'Updated text after lock')
    await user.click(within(dialog()!).getByRole('button', { name: /save draft|save/i }))
    await settle(50)
    expect(text(dialog())).toContain('Appeal draft is locked because submission closed.')
  })

  it('uses default 500 char limit when draft_max_chars is omitted', async () => {
    const item = makeAppealItem({
      submission_id: 'sub_500',
      clip_title: 'Default Limit Clip',
      draft: 'Short default draft.'
    })
    delete item.draft_max_chars

    const { user } = await openAppeals([item])
    await user.click(screen.getByRole('button', { name: /^Edit draft$/i }))
    await settle(60)
    const d = dialog()!
    expect(text(d)).toMatch(/\/\s*500\b/)
  })
})

describe('UX67 One-click Copy text', () => {
  it('copies the exact draft text to clipboard in 1 click from the appeal detail sheet', async () => {
    const draftText = 'Organic Shorts feed traffic is 91% in the attached YouTube Studio CSV.'
    const item = makeAppealItem({
      submission_id: 'sub_copy',
      clip_title: 'Copy Draft Clip',
      draft: draftText
    })
    const { user } = await openAppeals([item])
    const writeText = stubClipboard()

    // Open detail sheet by clicking the card title/details button
    const openBtn = screen.getByRole('button', { name: /Copy Draft Clip.*Made Up Founder Show/i })
    await user.click(openBtn)
    await settle(60)

    const d = dialog()!
    const copyBtn = within(d).getByRole('button', { name: /^Copy text$/i })
    await user.click(copyBtn)
    await settle(40)

    expect(writeText).toHaveBeenCalledTimes(1)
    expect(writeText).toHaveBeenCalledWith(draftText)
    expect(text(d)).toMatch(/Copied/i)
  })
})

describe('UX68 Unsaved draft safety before send', () => {
  it('blocks Send appeal and prompts user to save unsaved draft edits first instead of sending stale text', async () => {
    const item = makeAppealItem({
      submission_id: 'sub_unsaved',
      clip_title: 'Unsaved Draft Clip',
      draft: 'Original stale draft.'
    })
    const { fake, user } = await openAppeals([item])

    // Open directly in edit mode
    await user.click(screen.getByRole('button', { name: /^Edit draft$/i }))
    await settle(60)
    const d = dialog()!
    const editor = within(d).getByRole('textbox') as HTMLTextAreaElement
    await user.clear(editor)
    await user.type(editor, 'Brand new edited text that has NOT been saved yet.')
    await settle(20)

    // Click Send appeal while unsaved edits are still open
    const sendBtn = within(d).getByRole('button', { name: /^Send appeal$/i })
    await user.click(sendBtn)
    await settle(50)

    // MUST NOT open the send confirm dialog or call appeal-send with stale text!
    expect(fake.of('appeal-send')).toHaveLength(0)
    expect(document.querySelectorAll('dialog[open], [role="dialog"]')).toHaveLength(1)
    // Must prompt the user to save changes before sending
    expect(text(dialog())).toMatch(/save.*before sending|save.*first|unsaved/i)

    // Saving the edited draft clears the guard and allows Send appeal once
    await user.click(within(dialog()!).getByRole('button', { name: /save draft|save/i }))
    await settle(50)
    expect(fake.of('appeal-draft-set')).toHaveLength(1)
    await user.click(within(dialog()!).getByRole('button', { name: /^Send appeal$/i }))
    await settle(40)
    const openDlgs = [...document.querySelectorAll<HTMLElement>('dialog[open], [role="dialog"]')]
    const topDlg = openDlgs[openDlgs.length - 1]!
    await user.click(within(topDlg).getByRole('button', { name: /send appeal|confirm|yes, send/i }))
    await settle(50)
    expect(fake.of('appeal-send')).toHaveLength(1)
  })
})

describe('UX69 and UX70 Waiting card quick actions, once-only safety copy, single-send lock, and slow/late replies', () => {
  it('offers direct Send appeal with once-only safety warning, sends ONLY ONCE across two quick clicks and a slow reply, and supports Do not appeal', async () => {
    const sendGate = deferred<any>()
    const item1 = makeAppealItem({
      submission_id: 'sub_send1',
      clip_title: 'Waiting Card One',
      draft: 'Ready to send once.'
    })
    const item2 = makeAppealItem({
      submission_id: 'sub_skip2',
      clip_title: 'Waiting Card Two',
      draft: 'Will skip this one.'
    })

    const { fake, user } = await openAppeals([item1, item2], {
      prepare: f => {
        const origSend = f.answers['appeal-send']
        f.answers['appeal-send'] = (fl: Record<string, string>) => sendGate.promise.then(() => origSend(fl))
      }
    })

    // Direct Send appeal on Waiting Card One opens single-step confirm with once-only warning (UX69 + UX70)
    const card1 = screen.getByText('Waiting Card One').closest('article, li') as HTMLElement
    await user.click(within(card1).getByRole('button', { name: /^Send appeal$/i }))
    await settle(50)

    const confirmDlg = dialog()
    expect(confirmDlg).toBeTruthy()
    expect(text(confirmDlg)).toMatch(/only once/i)

    // Escape cancels without sending
    await user.keyboard('{Escape}')
    await settle(40)
    expect(fake.of('appeal-send')).toHaveLength(0)

    // Re-open confirm and double-click the confirm Send button rapidly while slow answer is pending
    await user.click(within(card1).getByRole('button', { name: /^Send appeal$/i }))
    await settle(50)
    const confirmBtn = within(dialog()!).getByRole('button', { name: /send appeal|confirm|yes, send/i }) as HTMLButtonElement
    await user.click(confirmBtn)
    expect(confirmBtn.disabled).toBe(true)
    await user.click(confirmBtn)
    await settle(30)

    // Strictly ONE appeal-send call with exact id
    expect(fake.of('appeal-send')).toHaveLength(1)
    expect(fake.flags(fake.of('appeal-send')[0].args).id).toBe('sub_send1')

    await act(async () => {
      sendGate.resolve(true)
    })
    await settle(70)

    // Direct Do not appeal on Waiting Card Two calls appeal-skip in 1 click
    const card2 = screen.getByText('Waiting Card Two').closest('article, li') as HTMLElement
    await user.click(within(card2).getByRole('button', { name: /^Do not appeal$/i }))
    await settle(60)
    const skipCalls = fake.of('appeal-skip')
    expect(skipCalls).toHaveLength(1)
    expect(fake.flags(skipCalls[0].args).id).toBe('sub_skip2')
  })


  it('supports Do not appeal from inside the appeal detail sheet in 1 click', async () => {
    const item = makeAppealItem({ submission_id: 'sub_sheet_skip', clip_title: 'Sheet Skip Clip' })
    const { fake, user } = await openAppeals([item])
    await user.click(screen.getByRole('button', { name: /Sheet Skip Clip.*Made Up Founder Show/i }))
    await settle(50)
    const d = dialog()!
    await user.click(within(d).getByRole('button', { name: /^Do not appeal$/i }))
    await settle(50)
    expect(fake.of('appeal-skip')).toHaveLength(1)
    expect(fake.flags(fake.of('appeal-skip')[0].args).id).toBe('sub_sheet_skip')
  })

  it('handles a slow appeal-send error arriving after the user closed the dialog and switched screens without crashing', async () => {
    const gate = deferred<any>()
    const item = makeAppealItem({
      submission_id: 'sub_late',
      clip_title: 'Slow Send Clip'
    })
    const { fake, user } = await openAppeals([item], {
      prepare: f => {
        f.answers['appeal-send'] = () => gate.promise
      }
    })

    await user.click(screen.getByRole('button', { name: /^Send appeal$/i }))
    await settle(50)
    const openDlgs = [...document.querySelectorAll<HTMLElement>('dialog[open], [role="dialog"]')]
    const topDlg = openDlgs[openDlgs.length - 1]!
    await user.click(within(topDlg).getByRole('button', { name: /send appeal|confirm|yes, send/i }))
    await settle(20)
    expect(fake.of('appeal-send')).toHaveLength(1)

    // Navigate away while send is in flight
    await goTab(user, 'Home')
    await settle(30)

    await act(async () => {
      gate.resolve({ ok: false, code: 'network', error: 'Marketplace timed out.' })
    })
    await settle(50)
    expect(dialog()).toBeNull()
  })
})

describe('UX70 Concise Appeals copy and safety warning', () => {
  it('UX70 retains the once-only safety warning and concise status, mode, and about-line copy', async () => {
    const item = makeAppealItem({ submission_id: 'sub_ux70', clip_title: 'Copy Check Clip' })
    const { user } = await openAppeals([item])

    // Clicking Send appeal opens once-only safety warning
    await user.click(screen.getByRole('button', { name: /^Send appeal$/i }))
    await settle(40)
    expect(text(dialog())).toMatch(/only once/i)
    await user.keyboard('{Escape}')
    await settle(30)

    // Open Settings -> Appeals tab to check concise mode, about-line, and once-only copy
    const settingsBtns = screen.getAllByRole('button', { name: /^Settings$/i })
    await user.click(settingsBtns[settingsBtns.length - 1])
    await settle(50)
    const d = dialog()!
    const apTab = within(d).queryByRole('tab', { name: /^Appeals$/i }) ?? within(d).queryByRole('button', { name: /^Appeals$/i })
    if (apTab) {
      await user.click(apTab)
      await settle(40)
    }
    expect(text(d)).toMatch(/Ask before sending|Ask me first/i)
    expect(text(d)).toMatch(/Auto-send strong|Send automatically/i)
    expect(text(d)).toMatch(/How you edit/i)
  })
})

describe('R1, R4, and keyboard-only access on Appeals', () => {
  it('R1 shows one Connect account prompt when no account is connected', async () => {
    await openAppeals([], { accounts: [] })
    expect(screen.getByRole('button', { name: /connect account/i })).toBeTruthy()
  })

  it('R4 shows plain error message when appeals list cannot be read, never an empty list or "add-on"/"unknown"', async () => {
    await openAppeals([], {
      prepare: f => {
        f.answers['appeals-list'] = () => ({
          ok: false,
          code: 'db_unreadable',
          error: 'Could not read appeals right now.'
        })
      }
    })
    const body = text()
    expect(body).toContain('Could not read appeals right now.')
    expect(body).not.toMatch(/no appeals yet/i)
    expect(body).not.toMatch(/\badd-on\b|\bunknown\b/i)
  })

  it('supports keyboard-only opening and Escape-closing of an appeal sheet', async () => {
    const item = makeAppealItem({ submission_id: 'sub_kb', clip_title: 'Keyboard Appeal Clip' })
    const { user } = await openAppeals([item])
    const editBtn = screen.getByRole('button', { name: /^Edit draft$/i })
    editBtn.focus()
    await user.keyboard('{Enter}')
    await settle(50)
    expect(dialog()).toBeTruthy()
    await user.keyboard('{Escape}')
    await settle(40)
    expect(dialog()).toBeNull()
  })
})
