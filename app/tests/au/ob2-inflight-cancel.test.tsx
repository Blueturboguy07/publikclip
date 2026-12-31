// @vitest-environment jsdom
// OB2 (last sentence in docs/INVARIANTS.md):
// Closing the connect box, or choosing another platform, while account-signin-start has not
// answered yet cancels that sign-in at the bot (account-signin-cancel with its session) as soon
// as the start answers, and no waiting screen appears for it.
import { act, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { dialog, home, rowOf, settle, text, withAccounts } from './kit'

const calls = (fake: any, verb: string) => fake.calls.filter((c: any) => c.verb === verb)

function deferred<T>() {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const cancelledSessions = (fake: any) =>
  calls(fake, 'account-signin-cancel').map((c: any) => {
    const idx = c.args.indexOf('--session')
    return idx >= 0 ? c.args[idx + 1] : null
  })

const polledSessions = (fake: any) =>
  calls(fake, 'account-signin-status').map((c: any) => {
    const idx = c.args.indexOf('--session')
    return idx >= 0 ? c.args[idx + 1] : null
  })

describe('OB2 Connect box closed or platform switched while account-signin-start is still in flight', () => {
  it('OB2-inflight-1 closed before account-signin-start answers: cancels that session on arrival and shows no waiting screen', async () => {
    const startDef = deferred<any>()
    let issuedSessionId = ''

    const { fake, user } = await home({}, f => {
      // R1: Home shows the Connect account dialog button once at least one account exists
      withAccounts([{ platform: 'tiktok', handle: 'zz_existing_r1', state: 'connected' }])(f)
      f.answers['account-signin-start'] = (_flags: any, next: () => any) => {
        const real = next()
        issuedSessionId = real.session_id
        return startDef.promise.then(() => real)
      }
    })

    await user.click(screen.getByRole('button', { name: /connect account/i }))
    await settle()
    await user.click(within(dialog()!).getByRole('button', { name: /youtube/i }))
    await settle()
    expect(calls(fake, 'account-signin-start')).toHaveLength(1)

    // Close connect box BEFORE account-signin-start answers
    await user.click(within(dialog()!).getByRole('button', { name: /^close$/i }))
    await settle()
    expect(dialog()).toBeNull()

    // Now the late account-signin-start answers
    await act(async () => {
      startDef.resolve(undefined)
    })
    await settle(80)

    expect(issuedSessionId).toBeTruthy()
    expect(cancelledSessions(fake)).toContain(issuedSessionId)
    expect(dialog()).toBeNull()
    expect(text()).not.toMatch(/browser window open|finish signing in|opening youtube/i)
    expect(polledSessions(fake)).not.toContain(issuedSessionId)
  })

  it('OB2-inflight-2 Instagram chosen while YouTube is still starting: YouTube is cancelled when it answers and only Instagram stays', async () => {
    const ytDef = deferred<any>()
    let ytSessionId = ''
    let igSessionId = ''

    const { fake, user } = await home({}, f => {
      // R1: Home shows the Connect account dialog button once at least one account exists
      withAccounts([{ platform: 'tiktok', handle: 'zz_existing_r1', state: 'connected' }])(f)
      f.signinHandle = (platform: string) => (platform === 'instagram' ? 'zz_ob2_ig_kept' : 'zz_ob2_yt_stale')
      f.signinQueue = [{ status: 'waiting' }, { status: 'waiting' }]
      f.answers['account-signin-start'] = (fl: any, next: () => any) => {
        const real = next()
        if (fl.platform === 'youtube') {
          ytSessionId = real.session_id
          return ytDef.promise.then(() => real)
        }
        igSessionId = real.session_id
        return real
      }
    })

    await user.click(screen.getByRole('button', { name: /connect account/i }))
    await settle()
    await user.click(within(dialog()!).getByRole('button', { name: /youtube/i }))
    await settle()
    expect(calls(fake, 'account-signin-start')).toHaveLength(1)

    // Choose Instagram while YouTube start has not answered yet
    const igBtn = within(dialog()!).getByRole('button', { name: /instagram/i })
    expect((igBtn as HTMLButtonElement).disabled).toBe(false)
    await user.click(igBtn)
    await settle()
    expect(calls(fake, 'account-signin-start')).toHaveLength(2)
    expect(igSessionId).toBeTruthy()

    // Now the stale YouTube start answers
    await act(async () => {
      ytDef.resolve(undefined)
    })
    await settle(100)

    // Stale YouTube session MUST be cancelled; live Instagram session MUST stay active
    expect(cancelledSessions(fake)).toContain(ytSessionId)
    expect(cancelledSessions(fake)).not.toContain(igSessionId)
    expect(polledSessions(fake)).not.toContain(ytSessionId)
    const dlgText = dialog()!.textContent ?? ''
    expect(dlgText).toMatch(/instagram/i)
    expect(dlgText).not.toMatch(/finish signing in on youtube|opening youtube/i)
  })

  it('OB2-inflight-3 reopening the connect box right after closing works normally even while the old start is still pending', async () => {
    const oldYtDef = deferred<any>()
    let oldYtSessionId = ''
    let newTtSessionId = ''

    const { fake, user } = await home({}, f => {
      // R1: Home shows the Connect account dialog button once at least one account exists
      withAccounts([{ platform: 'instagram', handle: 'zz_existing_r1', state: 'connected' }])(f)
      f.signinHandle = (platform: string) => (platform === 'tiktok' ? 'zz_ob2_tt_reopen' : 'zz_ob2_yt_old')
      f.answers['account-signin-start'] = (fl: any, next: () => any) => {
        const real = next()
        if (fl.platform === 'youtube') {
          oldYtSessionId = real.session_id
          return oldYtDef.promise.then(() => real)
        }
        newTtSessionId = real.session_id
        return real
      }
    })

    // Open -> click YouTube (pending) -> close immediately
    await user.click(screen.getByRole('button', { name: /connect account/i }))
    await settle()
    await user.click(within(dialog()!).getByRole('button', { name: /youtube/i }))
    await settle()
    await user.click(within(dialog()!).getByRole('button', { name: /^close$/i }))
    await settle()
    expect(dialog()).toBeNull()

    // Reopen right away while old YouTube start is STILL pending, and connect TikTok
    await user.click(screen.getByRole('button', { name: /connect account/i }))
    await settle()
    const ttBtn = within(dialog()!).getByRole('button', { name: /tiktok/i })
    expect((ttBtn as HTMLButtonElement).disabled).toBe(false)
    await user.click(ttBtn)
    await settle()

    // Now the stale YouTube start finally answers
    await act(async () => {
      oldYtDef.resolve(undefined)
    })
    await settle(600)

    expect(cancelledSessions(fake)).toContain(oldYtSessionId)
    expect(cancelledSessions(fake)).not.toContain(newTtSessionId)
    expect(fake.state.accounts.some((a: any) => a.platform === 'tiktok' && a.handle === 'zz_ob2_tt_reopen')).toBe(true)
    expect(fake.state.accounts.some((a: any) => a.platform === 'youtube')).toBe(false)
  })

  it('OB2-inflight-4 a start that answers with an error after closing shows nothing on screen or when reopened later', async () => {
    const startDef = deferred<any>()
    const lateError = 'Made-up late start error 88421'

    const { fake, user } = await home({}, f => {
      // R1: Home shows the Connect account dialog button once at least one account exists
      withAccounts([{ platform: 'tiktok', handle: 'zz_existing_r1', state: 'connected' }])(f)
      f.answers['account-signin-start'] = () => startDef.promise
    })

    await user.click(screen.getByRole('button', { name: /connect account/i }))
    await settle()
    await user.click(within(dialog()!).getByRole('button', { name: /youtube/i }))
    await settle()

    // Close before start answers
    await user.click(within(dialog()!).getByRole('button', { name: /^close$/i }))
    await settle()
    expect(dialog()).toBeNull()

    // Start answers with an error after closing
    await act(async () => {
      startDef.resolve({ ok: false, code: 'signin_failed', error: lateError })
    })
    await settle(80)

    // Nothing shown on Home, no bogus cancel call
    expect(text()).not.toContain(lateError)
    expect(calls(fake, 'account-signin-cancel')).toHaveLength(0)

    // Reopening connect box later must NOT show the stale error either
    await user.click(screen.getByRole('button', { name: /connect account/i }))
    await settle()
    expect(text()).not.toContain(lateError)
  })

  it('OB2-inflight-5 Sign in again on an existing account cancels late start on close, works on reopen, and hides late errors', async () => {
    const firstDef = deferred<any>()
    const errDef = deferred<any>()
    let firstSid = ''
    let secondSid = ''
    let startCount = 0
    const lateReauthError = 'Made-up late reauth error 77312'

    const { fake, user } = await home({}, f => {
      withAccounts([{ platform: 'youtube', handle: 'zz_ob2_reauth_yt', state: 'sign_in_again' }])(f)
      f.signinHandle = 'zz_ob2_reauth_yt'
      f.answers['account-signin-start'] = (_fl: any, next: () => any) => {
        startCount += 1
        if (startCount === 1) {
          const real = next()
          firstSid = real.session_id
          return firstDef.promise.then(() => real)
        }
        if (startCount === 2) {
          return errDef.promise
        }
        const real = next()
        secondSid = real.session_id
        return real
      }
    })

    const aid = fake.state.accounts[0].id

    // (a) Click Sign in again -> close before start #1 answers -> resolve #1 -> cancelled, no waiting screen
    await user.click(within(rowOf(aid)).getByRole('button', { name: /sign in again/i }))
    await waitFor(() => expect(calls(fake, 'account-signin-start')).toHaveLength(1), { timeout: 2000 })
    await user.click(within(dialog()!).getByRole('button', { name: /^close$/i }))
    await settle()
    expect(dialog()).toBeNull()

    await act(async () => {
      firstDef.resolve(undefined)
    })
    await settle(80)
    expect(cancelledSessions(fake)).toContain(firstSid)
    expect(dialog()).toBeNull()
    expect(polledSessions(fake)).not.toContain(firstSid)

    // (b) Click Sign in again -> close before start #2 errors -> resolve error -> nothing shown
    await user.click(within(rowOf(aid)).getByRole('button', { name: /sign in again/i }))
    await waitFor(() => expect(calls(fake, 'account-signin-start')).toHaveLength(2), { timeout: 2000 })
    await user.click(within(dialog()!).getByRole('button', { name: /^close$/i }))
    await settle()

    await act(async () => {
      errDef.resolve({ ok: false, code: 'signin_failed', error: lateReauthError })
    })
    await settle(80)
    expect(text()).not.toContain(lateReauthError)

    // (c) Reopen Sign in again right after -> works normally and reconnects cleanly
    await user.click(within(rowOf(aid)).getByRole('button', { name: /sign in again/i }))
    await waitFor(
      () => {
        expect(secondSid).toBeTruthy()
        expect(fake.state.accounts[0].state).toBe('connected')
      },
      { timeout: 3000 }
    )
    expect(text()).not.toContain(lateReauthError)
    expect(cancelledSessions(fake)).not.toContain(secondSid)
  })
})
