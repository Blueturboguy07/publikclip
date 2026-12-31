// @vitest-environment jsdom
// OB2 (two last sentences in docs/INVARIANTS.md):
// In every state in which a sign-in is still open (downloading the browser, opening, waiting,
// picking a channel), Cancel, Close and the choice of another platform each cancel exactly that
// session at the bot, once. After that nothing of it comes back: a status or channel answer that
// arrives later changes nothing on screen, adds no account to the box and shows no error.
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterEach, describe, expect, it, vi } from 'vitest'
// @ts-expect-error plain JavaScript shared with the browser check
import { installFake } from './fake.js'
import { SEED, dialog, rowOf, text, withAccounts } from './kit'

type EntryMode = 'connect_account' | 'sign_in_again'
type OpenState =
  | 'starting'
  | 'downloading_browser'
  | 'opening'
  | 'waiting'
  | 'pick_channel_before_click'
  | 'pick_channel_while_answering'
type WayOut = 'cancel' | 'close' | 'escape' | 'another_platform' | 'page_away'
type EndedState = 'connected' | 'closed' | 'timeout' | 'error'

const FAKE_CHANNELS = [
  { channel_id: 'UCaaaaaaaaaaaaaaaaaaaaaa', title: 'Alpha Test Channel', handle: 'zz_alpha_ch' },
  { channel_id: 'UCbbbbbbbbbbbbbbbbbbbbbb', title: 'Beta Test Channel', handle: 'zz_beta_ch' }
]

function deferred<T>() {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const callsOf = (fake: any, verb: string) => fake.calls.filter((c: any) => c.verb === verb)

const sessionFlag = (args: string[]): string | null => {
  const i = args.indexOf('--session')
  return i >= 0 ? args[i + 1] : null
}

const cancelledSessions = (fake: any): string[] =>
  callsOf(fake, 'account-signin-cancel').map((c: any) => sessionFlag(c.args)).filter(Boolean) as string[]

const statusCallsFor = (fake: any, sid: string) =>
  callsOf(fake, 'account-signin-status').filter((c: any) => sessionFlag(c.args) === sid)

const flushMicrotasks = async (rounds = 8) => {
  for (let i = 0; i < rounds; i += 1) {
    await act(async () => {
      await Promise.resolve()
    })
  }
}

const advance = async (ms: number) => {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
  await flushMicrotasks(4)
}

async function mountApp(init: object = {}, prepare?: (fake: any) => void) {
  cleanup()
  localStorage.clear()
  sessionStorage.clear()
  vi.resetModules()
  const fake = installFake(window, init)
  prepare?.(fake)
  const App = (await import('../../src/App')).default
  const view = render(<App />)
  await flushMicrotasks(8)
  return { fake, view }
}

async function mountHome(init: object = {}, prepare?: (fake: any) => void) {
  const { fake, view } = await mountApp(init, prepare)
  const nav = screen.getAllByRole('navigation')[0]
  const homeTab = within(nav).queryByRole('button', { name: 'Home' })
  if (homeTab) {
    fireEvent.click(homeTab)
    await flushMicrotasks(8)
  }
  return { fake, view }
}

function makeStartStatus(state: OpenState): string {
  if (state === 'downloading_browser') return 'downloading_browser'
  if (state === 'opening') return 'opening'
  return 'waiting'
}

async function enterOpenState(entry: EntryMode, state: OpenState) {
  const startDef = deferred<any>()
  const pickDef = deferred<any>()
  let issuedSid = ''
  let otherSid = ''
  let pickStarted = false

  const { fake, view } = await mountHome({}, f => {
    if (entry === 'sign_in_again') {
      withAccounts([{ platform: 'youtube', handle: 'zz_reauth_tbl', state: 'sign_in_again' }])(f)
    } else {
      // R1: Home shows Connect account dialog button once an account exists
      withAccounts([{ platform: 'tiktok', handle: 'zz_existing_r1', state: 'connected' }])(f)
    }
    f.signinHandle = (plat: string) => (plat === 'instagram' ? 'zz_ig_switched' : 'zz_yt_tbl')

    f.answers['account-signin-start'] = (fl: any, next: () => any) => {
      const real = next()
      if (state === 'starting' && !issuedSid) {
        issuedSid = real.session_id
        return startDef.promise.then(() => ({ ...real, status: 'opening' }))
      }
      if (!issuedSid) {
        issuedSid = real.session_id
        return {
          ...real,
          status: makeStartStatus(state),
          detail: state === 'downloading_browser' ? 'Downloading Chromium (one-time)...' : real.detail
        }
      }
      otherSid = real.session_id
      return { ...real, status: 'waiting' }
    }

    f.answers['account-signin-status'] = (fl: any) => {
      const sid = fl.session
      if (sid === issuedSid) {
        if (state === 'downloading_browser') {
          return {
            ok: true,
            session_id: sid,
            platform: 'youtube',
            status: 'downloading_browser',
            progress_pct: 42,
            detail: 'Downloading Chromium (42%)...',
            channels: [],
            account: null,
            handle_seen: null,
            expected_handle: null,
            error: null,
            code: null
          }
        }
        if (state === 'opening') {
          return {
            ok: true,
            session_id: sid,
            platform: 'youtube',
            status: 'opening',
            progress_pct: 100,
            detail: 'Opening YouTube...',
            channels: [],
            account: null,
            handle_seen: null,
            expected_handle: null,
            error: null,
            code: null
          }
        }
        if (state === 'pick_channel_before_click' || state === 'pick_channel_while_answering') {
          return {
            ok: true,
            session_id: sid,
            platform: 'youtube',
            status: 'pick_channel',
            progress_pct: 100,
            detail: 'Pick a channel',
            channels: FAKE_CHANNELS,
            account: null,
            handle_seen: null,
            expected_handle: null,
            error: null,
            code: null
          }
        }
        return {
          ok: true,
          session_id: sid,
          platform: 'youtube',
          status: 'waiting',
          progress_pct: 100,
          detail: 'Browser window open.',
          channels: [],
          account: null,
          handle_seen: null,
          expected_handle: null,
          error: null,
          code: null
        }
      }
      return {
        ok: true,
        session_id: sid,
        platform: 'instagram',
        status: 'waiting',
        progress_pct: 100,
        detail: 'Browser window open.',
        channels: [],
        account: null,
        handle_seen: null,
        expected_handle: null,
        error: null,
        code: null
      }
    }

    f.answers['account-signin-pick'] = () => {
      pickStarted = true
      return pickDef.promise
    }
  })

  if (entry === 'connect_account') {
    fireEvent.click(screen.getByRole('button', { name: /connect account/i }))
    await flushMicrotasks(6)
    fireEvent.click(within(dialog()!).getByRole('button', { name: /youtube/i }))
    await flushMicrotasks(6)
  } else {
    const aid = fake.state.accounts[0].id
    fireEvent.click(within(rowOf(aid)).getByRole('button', { name: /sign in again/i }))
    await flushMicrotasks(6)
  }

  expect(callsOf(fake, 'account-signin-start').length).toBe(1)

  if (state === 'pick_channel_before_click' || state === 'pick_channel_while_answering') {
    await advance(400)
    expect(within(dialog()!).getByText(/pick a channel/i)).toBeTruthy()
    if (state === 'pick_channel_while_answering') {
      fireEvent.click(within(dialog()!).getByRole('button', { name: /alpha test channel/i }))
      await flushMicrotasks(6)
      expect(pickStarted).toBe(true)
    }
  } else if (state === 'downloading_browser') {
    expect(within(dialog()!).getByRole('progressbar')).toBeTruthy()
  } else if (state === 'opening') {
    expect(within(dialog()!).getByText(/opening youtube/i)).toBeTruthy()
  } else if (state === 'waiting') {
    expect(within(dialog()!).getByText(/browser window open/i)).toBeTruthy()
  }

  return {
    fake,
    view,
    getIssuedSid: () => issuedSid,
    getOtherSid: () => otherSid,
    startDef,
    pickDef
  }
}

async function leaveBy(wayOut: WayOut, view: ReturnType<typeof render>) {
  if (wayOut === 'cancel') {
    const cancelBtn = within(dialog()!).getByRole('button', { name: /^cancel$/i }) as HTMLButtonElement
    expect(cancelBtn.disabled).toBe(false)
    fireEvent.click(cancelBtn)
    await flushMicrotasks(8)
    return
  }
  if (wayOut === 'close') {
    fireEvent.click(within(dialog()!).getByRole('button', { name: /^close$/i }))
    await flushMicrotasks(8)
    return
  }
  if (wayOut === 'escape') {
    fireEvent.keyDown(document, { key: 'Escape', code: 'Escape' })
    await flushMicrotasks(8)
    return
  }
  if (wayOut === 'another_platform') {
    const igBtn = within(dialog()!).getByRole('button', { name: /instagram/i }) as HTMLButtonElement
    expect(igBtn.disabled).toBe(false)
    fireEvent.click(igBtn)
    await flushMicrotasks(8)
    return
  }
  view.unmount()
  await flushMicrotasks(8)
}

afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

// ============================================================================
// TABLE 1: Every open sign-in state x every way out x both entry points
// ============================================================================
interface OpenCancelRow {
  entry: EntryMode
  state: OpenState
  wayOut: WayOut
}

const OPEN_STATES_AFTER_START: OpenState[] = [
  'downloading_browser',
  'opening',
  'waiting',
  'pick_channel_before_click',
  'pick_channel_while_answering'
]
const WAYS_AFTER_START: WayOut[] = ['cancel', 'close', 'escape', 'page_away']

const OPEN_CANCEL_ROWS: OpenCancelRow[] = [
  ...(['connect_account', 'sign_in_again'] as EntryMode[]).flatMap(entry =>
    OPEN_STATES_AFTER_START.flatMap(state =>
      WAYS_AFTER_START.map(wayOut => ({ entry, state, wayOut }))
    )
  ),
  // Starting (platform buttons shown for connect_account, so another_platform applies here too)
  { entry: 'connect_account', state: 'starting', wayOut: 'another_platform' },
  { entry: 'connect_account', state: 'starting', wayOut: 'close' },
  { entry: 'connect_account', state: 'starting', wayOut: 'escape' },
  { entry: 'connect_account', state: 'starting', wayOut: 'page_away' },
  { entry: 'sign_in_again', state: 'starting', wayOut: 'close' },
  { entry: 'sign_in_again', state: 'starting', wayOut: 'escape' },
  { entry: 'sign_in_again', state: 'starting', wayOut: 'page_away' }
]

describe('OB2 Table 1: open sign-in states x ways out x entry points', () => {
  it.each(OPEN_CANCEL_ROWS)(
    '[$entry] state=$state wayOut=$wayOut cancels exact session once with no further status calls',
    async ({ entry, state, wayOut }) => {
      vi.useFakeTimers()
      const ctx = await enterOpenState(entry, state)
      const sid = ctx.getIssuedSid()
      expect(sid).toBeTruthy()

      const statusBeforeExit = statusCallsFor(ctx.fake, sid).length
      await leaveBy(wayOut, ctx.view)

      if (state === 'starting') {
        await act(async () => {
          ctx.startDef.resolve(undefined)
        })
        await flushMicrotasks(8)
      }

      // Advance past multiple POLL_MS intervals to prove polling stopped for sid
      await advance(3500)

      const cancels = cancelledSessions(ctx.fake)
      expect(cancels.filter(s => s === sid)).toHaveLength(1)
      expect(cancels.filter(s => s !== sid)).toHaveLength(0)
      expect(statusCallsFor(ctx.fake, sid).length).toBe(statusBeforeExit)

      if (wayOut === 'close' || wayOut === 'escape') {
        expect(dialog()).toBeNull()
      } else if (wayOut === 'cancel') {
        expect(text(dialog())).not.toMatch(/browser window open|opening youtube|downloading chromium|pick a channel/i)
      } else if (wayOut === 'another_platform') {
        expect(ctx.getOtherSid()).toBeTruthy()
        expect(ctx.getOtherSid()).not.toBe(sid)
        expect(text(dialog())).toMatch(/instagram/i)
        expect(text(dialog())).not.toMatch(/opening youtube|finish signing in on youtube/i)
      }
    }
  )

  it('[first_start_inline] leaving First Start via Skip cancels the open inline sign-in once with no further status calls', async () => {
    vi.useFakeTimers()
    let issuedSid = ''
    const { fake } = await mountApp({ setup: { has_gemini_key: true, onboarded: false } }, f => {
      f.answers['account-signin-start'] = (_fl: any, next: () => any) => {
        const real = next()
        issuedSid = real.session_id
        return { ...real, status: 'waiting' }
      }
      f.answers['account-signin-status'] = (fl: any) => ({
        ok: true,
        session_id: fl.session,
        platform: 'youtube',
        status: 'waiting',
        progress_pct: 100,
        detail: 'Browser window open.',
        channels: [],
        account: null,
        handle_seen: null,
        expected_handle: null,
        error: null,
        code: null
      })
    })

    fireEvent.click(screen.getByRole('button', { name: /youtube/i }))
    await flushMicrotasks(8)
    expect(issuedSid).toBeTruthy()
    expect(screen.getByText(/browser window open/i)).toBeTruthy()

    const statusBefore = statusCallsFor(fake, issuedSid).length
    fireEvent.click(screen.getByRole('button', { name: /skip/i }))
    await flushMicrotasks(8)
    await advance(3500)

    const cancels = cancelledSessions(fake)
    expect(cancels.filter(s => s === issuedSid)).toHaveLength(1)
    expect(cancels.filter(s => s !== issuedSid)).toHaveLength(0)
    expect(statusCallsFor(fake, issuedSid).length).toBe(statusBefore)
  })
})

// ============================================================================
// TABLE 2: Late status & channel answers under way when the user left
// ============================================================================
type LateKind =
  | 'status:downloading_browser'
  | 'status:opening'
  | 'status:waiting'
  | 'status:pick_channel'
  | 'status:connected'
  | 'status:wrong_account'
  | 'status:closed'
  | 'status:timeout'
  | 'status:error'
  | 'status:cancelled'
  | 'status:bridge_error'
  | 'status:rejected'
  | 'pick:good'
  | 'pick:bad'
  | 'pick:rejected'

interface LateAnswerRow {
  kind: LateKind
  wayOut: 'close' | 'cancel'
  sentinel: string
}

const LATE_ANSWER_ROWS: LateAnswerRow[] = [
  { kind: 'status:downloading_browser', wayOut: 'close', sentinel: 'LATE_DL_9001' },
  { kind: 'status:opening', wayOut: 'close', sentinel: 'LATE_OPEN_9002' },
  { kind: 'status:waiting', wayOut: 'close', sentinel: 'LATE_WAIT_9003' },
  { kind: 'status:pick_channel', wayOut: 'close', sentinel: 'LATE_PICK_CH_9004' },
  { kind: 'status:connected', wayOut: 'close', sentinel: 'zz_late_saved_9005' },
  { kind: 'status:wrong_account', wayOut: 'close', sentinel: 'LATE_WRONG_ACCT_9006' },
  { kind: 'status:closed', wayOut: 'close', sentinel: 'LATE_CLOSED_9007' },
  { kind: 'status:timeout', wayOut: 'close', sentinel: 'LATE_TIMEOUT_9008' },
  { kind: 'status:error', wayOut: 'close', sentinel: 'LATE_STATUS_ERR_9009' },
  { kind: 'status:cancelled', wayOut: 'close', sentinel: 'LATE_CANCELLED_9010' },
  { kind: 'status:bridge_error', wayOut: 'close', sentinel: 'LATE_BRIDGE_ERR_9011' },
  { kind: 'status:rejected', wayOut: 'close', sentinel: 'LATE_REJECT_ERR_9012' },
  { kind: 'pick:good', wayOut: 'close', sentinel: 'zz_late_pick_saved_9013' },
  { kind: 'pick:bad', wayOut: 'close', sentinel: 'LATE_PICK_BAD_9014' },
  { kind: 'pick:rejected', wayOut: 'close', sentinel: 'LATE_PICK_REJECT_9015' },
  // Also after clicking Cancel (box stays open on platform picker)
  { kind: 'status:connected', wayOut: 'cancel', sentinel: 'zz_cancel_saved_9016' },
  { kind: 'status:wrong_account', wayOut: 'cancel', sentinel: 'LATE_CANCEL_WRONG_9017' },
  { kind: 'status:error', wayOut: 'cancel', sentinel: 'LATE_CANCEL_ERR_9018' },
  { kind: 'status:bridge_error', wayOut: 'cancel', sentinel: 'LATE_CANCEL_BRIDGE_9019' },
  { kind: 'status:rejected', wayOut: 'cancel', sentinel: 'LATE_CANCEL_REJECT_9020' },
  { kind: 'pick:good', wayOut: 'cancel', sentinel: 'zz_cancel_pick_saved_9021' },
  { kind: 'pick:bad', wayOut: 'cancel', sentinel: 'LATE_CANCEL_PICK_BAD_9022' },
  { kind: 'pick:rejected', wayOut: 'cancel', sentinel: 'LATE_CANCEL_PICK_REJ_9023' }
]

describe('OB2 Table 2: late status and channel answers under way when the user left', () => {
  it.each(LATE_ANSWER_ROWS)(
    'kind=$kind wayOut=$wayOut changes nothing in box and shows no error, also after reopen',
    async ({ kind, wayOut, sentinel }) => {
      vi.useFakeTimers()
      const inflightDef = deferred<any>()
      let issuedSid = ''
      let inflightStarted = false
      const isPick = kind.startsWith('pick:')
      const maySaveAccount = kind === 'status:connected' || kind === 'pick:good'

      const { fake, view } = await mountHome({}, f => {
        // R1: Home shows Connect account dialog button once an account exists
        withAccounts([{ platform: 'tiktok', handle: 'zz_existing_r1', state: 'connected' }])(f)
        f.answers['account-signin-start'] = (_fl: any, next: () => any) => {
          const real = next()
          issuedSid = real.session_id
          return { ...real, status: 'waiting' }
        }
        f.answers['account-signin-status'] = (fl: any) => {
          if (isPick) {
            return {
              ok: true,
              session_id: fl.session,
              platform: 'youtube',
              status: 'pick_channel',
              progress_pct: 100,
              detail: 'Pick a channel',
              channels: FAKE_CHANNELS,
              account: null,
              handle_seen: null,
              expected_handle: null,
              error: null,
              code: null
            }
          }
          inflightStarted = true
          return inflightDef.promise
        }
        f.answers['account-signin-pick'] = () => {
          inflightStarted = true
          return inflightDef.promise
        }
      })

      fireEvent.click(screen.getByRole('button', { name: /connect account/i }))
      await flushMicrotasks(6)
      fireEvent.click(within(dialog()!).getByRole('button', { name: /youtube/i }))
      await flushMicrotasks(6)
      expect(issuedSid).toBeTruthy()

      // Trigger the in-flight status poll (or reach pick_channel and trigger in-flight pick)
      await advance(400)
      if (isPick) {
        expect(within(dialog()!).getByText(/pick a channel/i)).toBeTruthy()
        fireEvent.click(within(dialog()!).getByRole('button', { name: /alpha test channel/i }))
        await flushMicrotasks(6)
      }
      expect(inflightStarted).toBe(true)

      const statusCountBeforeExit = statusCallsFor(fake, issuedSid).length
      await leaveBy(wayOut, view)

      const cancels = cancelledSessions(fake)
      expect(cancels.filter(s => s === issuedSid)).toHaveLength(1)
      expect(cancels.filter(s => s !== issuedSid)).toHaveLength(0)

      const screenBeforeLateAnswer = text()

      // Now deliver the late answer that was under way when the user left
      const savedAccount = fake.account({
        platform: 'youtube',
        handle: sentinel,
        state: 'connected',
        active: true,
        posting: false
      })
      if (maySaveAccount) {
        fake.state.accounts.push(savedAccount)
      }

      await act(async () => {
        if (kind === 'status:rejected' || kind === 'pick:rejected') {
          inflightDef.reject(new Error(sentinel))
        } else if (kind === 'status:bridge_error' || kind === 'pick:bad') {
          inflightDef.resolve({ ok: false, code: 'signin_failed', error: sentinel })
        } else if (kind === 'pick:good') {
          inflightDef.resolve({ ok: true, account: savedAccount, reconnected: false })
        } else {
          const st = kind.slice('status:'.length)
          inflightDef.resolve({
            ok: true,
            session_id: issuedSid,
            platform: 'youtube',
            status: st,
            progress_pct: st === 'downloading_browser' ? 60 : 100,
            detail: sentinel,
            channels: st === 'pick_channel' ? [{ channel_id: 'UCzzzzzzzzzzzzzzzzzzzzzz', title: sentinel, handle: 'zz_late_ch' }] : [],
            account: st === 'connected' ? savedAccount : null,
            handle_seen: st === 'wrong_account' ? 'zz_wrong_late' : st === 'connected' ? sentinel : null,
            expected_handle: st === 'wrong_account' ? 'zz_expected' : null,
            error: ['wrong_account', 'closed', 'timeout', 'error'].includes(st) ? sentinel : null,
            code: st === 'error' ? 'signin_failed' : st
          })
        }
      })
      await flushMicrotasks(10)
      await advance(2500)

      // No more status calls for the cancelled session
      expect(statusCallsFor(fake, issuedSid).length).toBe(statusCountBeforeExit)

      if (wayOut === 'close') {
        expect(dialog()).toBeNull()
        if (!maySaveAccount) {
          expect(text()).toBe(screenBeforeLateAnswer)
          expect(text()).not.toContain(sentinel)
        } else {
          expect(screen.queryByRole('alert')).toBeNull()
        }

        // Reopen the box: must show a clean platform picker with nothing from the cancelled session
        fireEvent.click(screen.getByRole('button', { name: /connect account/i }))
        await flushMicrotasks(8)
        const dlg = dialog()!
        expect(dlg).toBeTruthy()
        expect(within(dlg).queryByRole('alert')).toBeNull()
        expect(text(dlg)).not.toMatch(/browser window open|opening youtube|downloading chromium|pick a channel|posting off|wrong account/i)
        expect(text(dlg)).not.toContain(sentinel)
      } else {
        // After Cancel, the box stayed open on the platform picker: late answer adds nothing
        const dlg = dialog()!
        expect(dlg).toBeTruthy()
        expect(within(dlg).queryByRole('alert')).toBeNull()
        expect(text(dlg)).not.toMatch(/browser window open|opening youtube|downloading chromium|pick a channel|posting off|wrong account/i)
        expect(text(dlg)).not.toContain(sentinel)
        if (!maySaveAccount) {
          expect(text()).toBe(screenBeforeLateAnswer)
        }
      }
    }
  )
})

// ============================================================================
// TABLE 3: Ended states (connected, closed, timeout, error) send NO cancel
// ============================================================================
interface EndedRow {
  entry: EntryMode
  endedState: EndedState
  wayOut: 'close' | 'escape' | 'page_away' | 'another_platform'
}

const ENDED_STATES: EndedState[] = ['connected', 'closed', 'timeout', 'error']

const ENDED_NO_CANCEL_ROWS: EndedRow[] = [
  ...(['connect_account', 'sign_in_again'] as EntryMode[]).flatMap(entry =>
    ENDED_STATES.map(endedState => ({ entry, endedState, wayOut: 'close' as const }))
  ),
  ...ENDED_STATES.map(endedState => ({ entry: 'connect_account' as const, endedState, wayOut: 'escape' as const })),
  ...ENDED_STATES.map(endedState => ({ entry: 'connect_account' as const, endedState, wayOut: 'page_away' as const })),
  ...ENDED_STATES.map(endedState => ({ entry: 'connect_account' as const, endedState, wayOut: 'another_platform' as const }))
]

describe('OB2 Table 3: ended states (connected, closed, timeout, error) send no cancel', () => {
  it.each(ENDED_NO_CANCEL_ROWS)(
    '[$entry] endedState=$endedState wayOut=$wayOut sends zero account-signin-cancel calls for that session',
    async ({ entry, endedState, wayOut }) => {
      vi.useFakeTimers()
      let endedSid = ''

      const { fake, view } = await mountHome({}, f => {
        if (entry === 'sign_in_again') {
          withAccounts([{ platform: 'youtube', handle: 'zz_ended_reauth', state: 'sign_in_again' }])(f)
        } else {
          // R1: Home shows Connect account dialog button once an account exists
          withAccounts([{ platform: 'tiktok', handle: 'zz_existing_r1', state: 'connected' }])(f)
        }
        f.answers['account-signin-start'] = (_fl: any, next: () => any) => {
          const real = next()
          if (!endedSid) endedSid = real.session_id
          return { ...real, status: 'waiting' }
        }
        f.answers['account-signin-status'] = (fl: any) => {
          if (fl.session !== endedSid) {
            return {
              ok: true,
              session_id: fl.session,
              platform: 'instagram',
              status: 'waiting',
              progress_pct: 100,
              detail: 'Browser window open.',
              channels: [],
              account: null,
              handle_seen: null,
              expected_handle: null,
              error: null,
              code: null
            }
          }
          if (endedState === 'connected') {
            const acc =
              entry === 'sign_in_again'
                ? { ...f.state.accounts[0], state: 'connected', state_why: null }
                : f.account({ platform: 'youtube', handle: 'zz_ended_ok', state: 'connected', posting: false })
            if (entry === 'connect_account') {
              f.state.accounts.push(acc)
            } else {
              f.state.accounts[0] = acc
            }
            return {
              ok: true,
              session_id: endedSid,
              platform: 'youtube',
              status: 'connected',
              progress_pct: 100,
              detail: 'Connected.',
              channels: [],
              account: acc,
              handle_seen: acc.handle,
              expected_handle: null,
              error: null,
              code: null
            }
          }
          return {
            ok: true,
            session_id: endedSid,
            platform: 'youtube',
            status: endedState,
            progress_pct: 100,
            detail: `Ended with ${endedState}`,
            channels: [],
            account: null,
            handle_seen: null,
            expected_handle: null,
            error: `Sign-in ended (${endedState}).`,
            code: endedState === 'closed' ? 'window_closed' : endedState
          }
        }
      })

      if (entry === 'connect_account') {
        fireEvent.click(screen.getByRole('button', { name: /connect account/i }))
        await flushMicrotasks(6)
        fireEvent.click(within(dialog()!).getByRole('button', { name: /youtube/i }))
        await flushMicrotasks(6)
      } else {
        const aid = fake.state.accounts[0].id
        fireEvent.click(within(rowOf(aid)).getByRole('button', { name: /sign in again/i }))
        await flushMicrotasks(6)
      }

      // Advance so status poll delivers the ended state
      await advance(450)
      expect(endedSid).toBeTruthy()
      if (endedState === 'connected') {
        expect(text(dialog())).toMatch(/posting off/i)
      } else if (endedState === 'closed') {
        expect(text(dialog())).toContain('The sign-in window closed before sign-in finished.') // R5
      } else {
        expect(text(dialog())).toContain(`Sign-in ended (${endedState}).`)
      }

      await leaveBy(wayOut, view)
      await advance(2500)

      expect(cancelledSessions(fake).filter(s => s === endedSid)).toHaveLength(0)
    }
  )
})

// ============================================================================
// PROPERTY TEST: random order of clicks and answers -> <= 1 open bot session,
// and when open it matches what the box shows.
// ============================================================================
type PropStep =
  | { kind: 'open_box' }
  | { kind: 'click_platform'; platform: 'youtube' | 'instagram' | 'tiktok' }
  | { kind: 'click_cancel' }
  | { kind: 'click_close' }
  | { kind: 'press_escape' }
  | { kind: 'click_channel' }
  | { kind: 'tick_poll' }
  | { kind: 'resolve_start'; pick: 'oldest' | 'newest'; outcome: 'downloading_browser' | 'opening' | 'waiting' | 'error' }
  | {
      kind: 'resolve_status'
      pick: 'oldest' | 'newest'
      outcome: 'downloading_browser' | 'opening' | 'waiting' | 'pick_channel' | 'connected' | 'closed' | 'timeout' | 'error' | 'wrong_account' | 'bridge_error'
    }
  | { kind: 'resolve_pick'; outcome: 'ok' | 'error' }

const stepArb: fc.Arbitrary<PropStep> = fc.oneof(
  { weight: 3, arbitrary: fc.constant<PropStep>({ kind: 'open_box' }) },
  { weight: 5, arbitrary: fc.constantFrom('youtube', 'instagram', 'tiktok').map(platform => ({ kind: 'click_platform' as const, platform })) },
  { weight: 3, arbitrary: fc.constant<PropStep>({ kind: 'click_cancel' }) },
  { weight: 3, arbitrary: fc.constant<PropStep>({ kind: 'click_close' }) },
  { weight: 2, arbitrary: fc.constant<PropStep>({ kind: 'press_escape' }) },
  { weight: 3, arbitrary: fc.constant<PropStep>({ kind: 'click_channel' }) },
  { weight: 4, arbitrary: fc.constant<PropStep>({ kind: 'tick_poll' }) },
  {
    weight: 5,
    arbitrary: fc
      .tuple(fc.constantFrom<'oldest' | 'newest'>('oldest', 'newest'), fc.constantFrom<'downloading_browser' | 'opening' | 'waiting' | 'error'>('downloading_browser', 'opening', 'waiting', 'error'))
      .map(([pick, outcome]) => ({ kind: 'resolve_start' as const, pick, outcome }))
  },
  {
    weight: 5,
    arbitrary: fc
      .tuple(
        fc.constantFrom<'oldest' | 'newest'>('oldest', 'newest'),
        fc.constantFrom<'downloading_browser' | 'opening' | 'waiting' | 'pick_channel' | 'connected' | 'closed' | 'timeout' | 'error' | 'wrong_account' | 'bridge_error'>(
          'downloading_browser',
          'opening',
          'waiting',
          'pick_channel',
          'connected',
          'closed',
          'timeout',
          'error',
          'wrong_account',
          'bridge_error'
        )
      )
      .map(([pick, outcome]) => ({ kind: 'resolve_status' as const, pick, outcome }))
  },
  {
    weight: 3,
    arbitrary: fc.constantFrom<'ok' | 'error'>('ok', 'error').map(outcome => ({ kind: 'resolve_pick' as const, outcome }))
  }
)

const PLAT_LABELS: Record<string, string> = { youtube: 'YouTube', instagram: 'Instagram', tiktok: 'TikTok' }

describe('OB2 Property Test: random clicks and out-of-order answers keep at most one open bot session matching the box', () => {
  it('after every step, at most one session is open at the bot and it is the one the box shows', async () => {
    await fc.assert(
      fc.asyncProperty(fc.array(stepArb, { minLength: 8, maxLength: 16 }), async steps => {
        vi.useFakeTimers()
        try {
          interface PendingStart {
            sid: string
            platform: 'youtube' | 'instagram' | 'tiktok'
            def: ReturnType<typeof deferred<any>>
          }
          interface PendingStatus {
            sid: string
            platform: 'youtube' | 'instagram' | 'tiktok'
            def: ReturnType<typeof deferred<any>>
          }
          interface PendingPick {
            sid: string
            def: ReturnType<typeof deferred<any>>
          }

          const openSessions = new Map<string, { platform: 'youtube' | 'instagram' | 'tiktok'; status: string }>()
          const knownPlatform = new Map<string, 'youtube' | 'instagram' | 'tiktok'>()
          const cancelCounts = new Map<string, number>()
          const pendingStarts: PendingStart[] = []
          const pendingStatuses: PendingStatus[] = []
          const pendingPicks: PendingPick[] = []
          let seq = 0

          const { fake } = await mountHome({}, f => {
            // R1: Home shows Connect account dialog button once an account exists
            withAccounts([{ platform: 'tiktok', handle: 'zz_existing_r1', state: 'connected' }])(f)
            f.answers['account-signin-start'] = (fl: any) => {
              const sid = `prop_sid_${++seq}`
              const platform = fl.platform as 'youtube' | 'instagram' | 'tiktok'
              knownPlatform.set(sid, platform)
              const def = deferred<any>()
              pendingStarts.push({ sid, platform, def })
              return def.promise
            }
            f.answers['account-signin-status'] = (fl: any) => {
              const sid = fl.session as string
              const platform = knownPlatform.get(sid) ?? 'youtube'
              const def = deferred<any>()
              pendingStatuses.push({ sid, platform, def })
              return def.promise
            }
            f.answers['account-signin-pick'] = (fl: any) => {
              const sid = fl.session as string
              const def = deferred<any>()
              pendingPicks.push({ sid, def })
              return def.promise
            }
            f.answers['account-signin-cancel'] = (fl: any) => {
              const sid = fl.session as string
              cancelCounts.set(sid, (cancelCounts.get(sid) ?? 0) + 1)
              openSessions.delete(sid)
              return { ok: true, session_id: sid, cancelled: true }
            }
          })

          const checkInvariant = () => {
            // 1. At most one session is open at the bot
            expect(openSessions.size).toBeLessThanOrEqual(1)
            // 2. Every cancelled session was cancelled at most once
            for (const count of cancelCounts.values()) {
              expect(count).toBeLessThanOrEqual(1)
            }
            const dlg = dialog()
            if (openSessions.size === 0) {
              if (dlg) {
                expect(text(dlg)).not.toMatch(/browser window open|opening (youtube|instagram|tiktok)|downloading chromium|pick a channel/i)
              }
            } else {
              // Exactly one open session at the bot -> the box MUST be open and showing THAT session
              const [[, meta]] = [...openSessions.entries()]
              expect(dlg).not.toBeNull()
              const dlgText = text(dlg)
              if (meta.status === 'pick_channel') {
                expect(dlgText).toMatch(/pick a channel/i)
              } else if (meta.status === 'downloading_browser') {
                expect(within(dlg!).queryByRole('progressbar')).not.toBeNull()
              } else if (meta.status === 'opening') {
                expect(dlgText).toContain(`Opening ${PLAT_LABELS[meta.platform]}`)
              } else {
                expect(dlgText).toContain(`Finish signing in on ${PLAT_LABELS[meta.platform]}`)
              }
            }
          }

          checkInvariant()

          for (const step of steps) {
            const dlg = dialog()
            if (step.kind === 'open_box') {
              if (!dlg) {
                const btn = screen.queryByRole('button', { name: /connect account/i })
                if (btn) {
                  fireEvent.click(btn)
                  await flushMicrotasks(6)
                }
              }
            } else if (step.kind === 'click_platform') {
              if (dlg) {
                const btn = within(dlg).queryByRole('button', { name: new RegExp(PLAT_LABELS[step.platform], 'i') }) as HTMLButtonElement | null
                if (btn && !btn.disabled) {
                  fireEvent.click(btn)
                  await flushMicrotasks(6)
                }
              }
            } else if (step.kind === 'click_cancel') {
              if (dlg) {
                const btn = within(dlg).queryByRole('button', { name: /^cancel$/i }) as HTMLButtonElement | null
                if (btn && !btn.disabled) {
                  fireEvent.click(btn)
                  await flushMicrotasks(8)
                }
              }
            } else if (step.kind === 'click_close') {
              if (dlg) {
                const btn = within(dlg).queryByRole('button', { name: /^close$/i }) as HTMLButtonElement | null
                if (btn) {
                  fireEvent.click(btn)
                  await flushMicrotasks(8)
                }
              }
            } else if (step.kind === 'press_escape') {
              if (dlg) {
                fireEvent.keyDown(document, { key: 'Escape', code: 'Escape' })
                await flushMicrotasks(8)
              }
            } else if (step.kind === 'click_channel') {
              if (dlg) {
                const btn = within(dlg).queryByRole('button', { name: /alpha test channel/i }) as HTMLButtonElement | null
                if (btn && !btn.disabled) {
                  fireEvent.click(btn)
                  await flushMicrotasks(6)
                }
              }
            } else if (step.kind === 'tick_poll') {
              await advance(400)
            } else if (step.kind === 'resolve_start') {
              if (pendingStarts.length > 0) {
                const item = step.pick === 'oldest' ? pendingStarts.shift()! : pendingStarts.pop()!
                await act(async () => {
                  if (step.outcome === 'error') {
                    item.def.resolve({ ok: false, code: 'signin_failed', error: `prop start err ${item.sid}` })
                  } else {
                    openSessions.set(item.sid, { platform: item.platform, status: step.outcome })
                    item.def.resolve({
                      ok: true,
                      session_id: item.sid,
                      platform: item.platform,
                      status: step.outcome,
                      browser_ready: step.outcome !== 'downloading_browser',
                      browser_kind: 'chromium',
                      visible_window: true,
                      visible_window_reason: 'Sign in inside the browser window.',
                      detail: step.outcome === 'downloading_browser' ? 'Downloading Chromium...' : 'Browser window open.'
                    })
                  }
                })
                await flushMicrotasks(10)
              }
            } else if (step.kind === 'resolve_status') {
              if (pendingStatuses.length > 0) {
                const item = step.pick === 'oldest' ? pendingStatuses.shift()! : pendingStatuses.pop()!
                await act(async () => {
                  if (step.outcome === 'bridge_error') {
                    openSessions.delete(item.sid)
                    item.def.resolve({ ok: false, code: 'status_failed', error: `prop status err ${item.sid}` })
                  } else {
                    const isTerminal = ['connected', 'closed', 'timeout', 'error', 'wrong_account'].includes(step.outcome)
                    if (isTerminal) {
                      openSessions.delete(item.sid)
                    } else if (openSessions.has(item.sid)) {
                      openSessions.set(item.sid, { platform: item.platform, status: step.outcome })
                    }
                    const acc =
                      step.outcome === 'connected'
                        ? fake.account({ platform: item.platform, handle: `zz_prop_${item.sid}`, state: 'connected', posting: false })
                        : null
                    if (acc) fake.state.accounts.push(acc)
                    item.def.resolve({
                      ok: true,
                      session_id: item.sid,
                      platform: item.platform,
                      status: step.outcome,
                      progress_pct: step.outcome === 'downloading_browser' ? 50 : 100,
                      detail: step.outcome === 'downloading_browser' ? 'Downloading Chromium...' : `status ${step.outcome}`,
                      channels: step.outcome === 'pick_channel' ? FAKE_CHANNELS : [],
                      account: acc,
                      handle_seen: acc ? acc.handle : step.outcome === 'wrong_account' ? 'zz_wrong_prop' : null,
                      expected_handle: null,
                      error: ['wrong_account', 'closed', 'timeout', 'error'].includes(step.outcome) ? `prop ${step.outcome}` : null,
                      code: step.outcome
                    })
                  }
                })
                await flushMicrotasks(10)
              }
            } else if (step.kind === 'resolve_pick') {
              if (pendingPicks.length > 0) {
                const item = pendingPicks.shift()!
                await act(async () => {
                  if (step.outcome === 'ok') {
                    openSessions.delete(item.sid)
                    const acc = fake.account({ platform: 'youtube', handle: `zz_pick_${item.sid}`, state: 'connected', posting: false })
                    fake.state.accounts.push(acc)
                    item.def.resolve({ ok: true, account: acc, reconnected: false })
                  } else {
                    item.def.resolve({ ok: false, code: 'pick_failed', error: `prop pick err ${item.sid}` })
                  }
                })
                await flushMicrotasks(10)
              }
            }

            checkInvariant()
          }
        } finally {
          cleanup()
          vi.useRealTimers()
        }
      }),
      { seed: SEED, numRuns: 25 }
    )
  })
})
