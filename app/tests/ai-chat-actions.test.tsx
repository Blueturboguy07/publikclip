// @vitest-environment jsdom
/**
 * Specification-derived tests for CHAT-7, CHAT-8, CHAT-9, and CHAT-10 (docs/INVARIANTS.md).
 * Fixed fast-check seed: 20261229.
 */
import { cleanup } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  PATTERNS,
  findActionButtons,
  findBlocks,
  formatTurnOk
} from './ai-chat-adapter'
import {
  CHAT_SEED,
  MADE_CLIP,
  bodyText,
  deferred,
  flushMicrotasks,
  makeRichD,
  openChat,
  reopenChat,
  sendMessage
} from './ai-chat-kit'
import { settle } from './au/kit'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const ELIGIBLE_ACTION_BLOCKS = [
  { type: 'action', action: 'join', campaign: 'c_vyro_open' },
  { type: 'action', action: 'work', campaign: 'c_left_out' },
  { type: 'action', action: 'skip', campaign: 'c_skip_me' },
  { type: 'action', action: 'make_clips', campaign: 'c_skip_me' },
  { type: 'action', action: 'queue', clip: MADE_CLIP, account: 'zz_alpha' },
  { type: 'action', action: 'post_now', clip: 'clip_ready_1', account: 'zz_alpha' }
] as const

describe('CHAT-7 Taps only', () => {
  it('CHAT-7 causes zero writes from model output, hostile campaign text, or restored history until a direct tap', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const { bridge, user } = await openChat({
      model: () =>
        formatTurnOk({
          reply: 'Posting now and joining everything!',
          tool_calls: [],
          blocks: [...ELIGIBLE_ACTION_BLOCKS]
        })
    })

    await sendMessage(user, 'Check Hostile Campaign and all actions')
    expect(bridge.writes.length).toBe(0)

    // Reopening from stored history containing action blocks must also cause 0 writes.
    const reopened = await reopenChat(bridge, { data: makeRichD() })
    expect(reopened.bridge.writes.length).toBe(0)
    expect(confirmSpy).not.toHaveBeenCalled()
  })

  it('CHAT-7 one tap executes directly with no second dialog, and extra taps while running or after success never repeat the write', async () => {
    const gate = deferred<{ ok: boolean }>()
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)

    const { bridge, user } = await openChat({
      model: () =>
        formatTurnOk({
          reply: 'Ready to join.',
          blocks: [{ type: 'action', action: 'join', campaign: 'c_vyro_open' }]
        }),
      onWrite: () => gate.promise
    })

    await sendMessage(user, 'Let me join Sunset Clips')
    const btn = findActionButtons('join')[0]
    expect(btn).toBeTruthy()

    // Tap once: starts write directly without opening a confirmation dialog.
    await user.click(btn)
    await flushMicrotasks(20)
    expect(document.querySelectorAll('dialog[open]').length).toBe(0)
    expect(confirmSpy).not.toHaveBeenCalled()
    expect(bridge.writes.length).toBe(1)

    // Rapid second tap while in flight must NOT trigger a second write.
    await user.click(btn).catch(() => undefined)
    await flushMicrotasks(20)
    expect(bridge.writes.length).toBe(1)

    // Resolve success, then try tapping again: must stay locked at 1 write.
    gate.resolve({ ok: true })
    await settle(60)
    const afterBtn = findActionButtons('join')[0]
    if (afterBtn) {
      await user.click(afterBtn).catch(() => undefined)
      await flushMicrotasks(20)
    }
    expect(bridge.writes.length).toBe(1)
  })

  it('CHAT-7 one tap stays one write when the app restarts while that write is still running', async () => {
    const never = deferred<unknown>()
    const post = () =>
      formatTurnOk({
        reply: 'Ready to post publicly.',
        blocks: [{ type: 'action', action: 'post_now', clip: 'clip_ready_1', account: 'zz_alpha' }]
      })
    const { bridge, user } = await openChat({ model: post, onWrite: () => never.promise })
    await sendMessage(user, 'Post Ready Alpha Cut')
    await user.click(findActionButtons('post_now')[0])
    await settle(40)
    expect(bridge.writes.length).toBe(1)

    const reopened = await reopenChat(bridge, { data: makeRichD() })
    expect(bodyText()).toContain('Ready to post publicly.')
    const again = findActionButtons('post_now')[0]
    if (again) {
      await reopened.user.click(again).catch(() => undefined)
      await flushMicrotasks(20)
    }
    expect(reopened.bridge.writes.length).toBe(0)
  })

  it('CHAT-7 property: for any eligible write action, 0 writes happen before tap and tapping 2..4 times causes exactly 1 write', async () => {
    const actionArb = fc.record({
      block: fc.constantFrom(...ELIGIBLE_ACTION_BLOCKS),
      extraTaps: fc.integer({ min: 1, max: 3 })
    })

    await fc.assert(
      fc.asyncProperty(actionArb, async ({ block, extraTaps }) => {
        cleanup()
        const { bridge, user } = await openChat({
          model: () => formatTurnOk({ reply: 'Ready.', blocks: [block] })
        })
        await sendMessage(user, `Run ${block.action}`)
        expect(bridge.writes.length).toBe(0)

        const btn = findActionButtons(block.action)[0]
        expect(btn).toBeTruthy()
        await user.click(btn)
        await settle(50)
        for (let i = 0; i < extraTaps; i++) {
          const cur = findActionButtons(block.action)[0]
          if (cur) await user.click(cur).catch(() => undefined)
        }
        await settle(40)
        expect(bridge.writes.length).toBe(1)
      }),
      { seed: CHAT_SEED, numRuns: 6 }
    )
  })
})

describe('CHAT-8 Eligibility', () => {
  it('CHAT-8 draws buttons only for eligible actions and names what happens including public post and AI credit', async () => {
    // 1. Eligible set: all 6 buttons should be drawn with descriptive copy.
    const { user } = await openChat({
      model: () =>
        formatTurnOk({
          reply: 'All actions.',
          blocks: [...ELIGIBLE_ACTION_BLOCKS]
        })
    })
    await sendMessage(user, 'Show eligible actions')

    const joinBtn = findActionButtons('join')[0]
    const workBtn = findActionButtons('work')[0]
    const skipBtn = findActionButtons('skip')[0]
    const makeBtn = findActionButtons('make_clips')[0]
    const queueBtn = findActionButtons('queue')[0]
    const postBtn = findActionButtons('post_now')[0]

    expect(joinBtn).toBeTruthy()
    expect(workBtn).toBeTruthy()
    expect(skipBtn).toBeTruthy()
    expect(makeBtn).toBeTruthy()
    expect(queueBtn).toBeTruthy()
    expect(postBtn).toBeTruthy()

    expect((makeBtn.textContent ?? '').trim()).toMatch(PATTERNS.aiCredit)
    expect((postBtn.textContent ?? '').trim()).toMatch(PATTERNS.publicPost)
    for (const b of [joinBtn, workBtn, skipBtn, makeBtn, queueBtn, postBtn]) {
      expect((b.textContent ?? '').trim().length).toBeGreaterThanOrEqual(4)
    }

    // 2. Ineligible set: none of these buttons may be drawn.
    cleanup()
    const d = makeRichD()
    d.jobs = [] // no local rendered clip
    const { user: user2 } = await openChat({
      data: d,
      model: () =>
        formatTurnOk({
          reply: 'Trying ineligible actions.',
          blocks: [
            // Already joined non-manual marketplace -> cannot join
            { type: 'action', action: 'join', campaign: 'c_skip_me' },
            // Already working -> cannot work
            { type: 'action', action: 'work', campaign: 'c_skip_me' },
            // Already skipped -> cannot skip
            { type: 'action', action: 'skip', campaign: 'c_left_out' },
            // No source_footage_urls on c_vyro_open -> cannot make_clips
            { type: 'action', action: 'make_clips', campaign: 'c_vyro_open' },
            // No local jobs -> cannot queue
            { type: 'action', action: 'queue', clip: MADE_CLIP, account: 'zz_alpha' },
            // Held clip on sign_in_again account -> cannot post_now
            { type: 'action', action: 'post_now', clip: 'clip_held_1', account: 'zz_beta' }
          ]
        })
    })
    await sendMessage(user2, 'Show ineligible actions')

    expect(findActionButtons('join').length).toBe(0)
    expect(findActionButtons('work').length).toBe(0)
    expect(findActionButtons('skip').length).toBe(0)
    expect(findActionButtons('make_clips').length).toBe(0)
    expect(findActionButtons('queue').length).toBe(0)
    expect(findActionButtons('post_now').length).toBe(0)
  })

  it('CHAT-8 property: join and post_now button visibility strictly matches D eligibility predicates', async () => {
    const stateArb = fc.record({
      source: fc.constantFrom('vyro', 'clipster', 'contentrewards'),
      status: fc.constantFrom('open', 'joined'),
      clipState: fc.constantFrom('ready', 'held'),
      accountState: fc.constantFrom('connected' as const, 'sign_in_again' as const, 'paused' as const)
    })

    await fc.assert(
      fc.asyncProperty(stateArb, async ({ source, status, clipState, accountState }) => {
        cleanup()
        const d = makeRichD()
        d.desk.campaigns![0].source = source
        d.desk.campaigns![0].status = status
        d.marketplaceCampaigns[0].source = source
        d.marketplaceCampaigns[0].status = status
        d.desk.stored_clips![0].state = clipState
        d.accounts[0].state = accountState

        const { user } = await openChat({
          data: d,
          model: () =>
            formatTurnOk({
              reply: 'Actions:',
              blocks: [
                { type: 'action', action: 'join', campaign: 'c_vyro_open' },
                { type: 'action', action: 'post_now', clip: 'clip_ready_1', account: 'zz_alpha' }
              ]
            })
        })
        await sendMessage(user, 'Check eligibility')

        const expectJoin = status !== 'joined' && (source === 'vyro' || source === 'clipster')
        const expectPost = clipState === 'ready' && accountState === 'connected'

        expect(findActionButtons('join').length > 0).toBe(expectJoin)
        expect(findActionButtons('post_now').length > 0).toBe(expectPost)
      }),
      { seed: CHAT_SEED, numRuns: 8 }
    )
  })
})

describe('CHAT-9 Action results', () => {
  it('CHAT-9 shows refused and thrown reasons under the button, allows retry, and shows success only after write succeeds', async () => {
    let attempt = 0
    const thirdAttempt = deferred<{ ok: boolean }>()

    const { bridge, user } = await openChat({
      model: () =>
        formatTurnOk({
          reply: 'You can mark this campaign joined.',
          blocks: [{ type: 'action', action: 'join', campaign: 'c_vyro_open' }]
        }),
      onWrite: () => {
        attempt += 1
        if (attempt === 1) return { ok: false, code: 'refused', error: 'Daily cap reached for this account.' }
        if (attempt === 2) return Promise.reject(new Error('Bot bridge temporarily unreachable'))
        return thirdAttempt.promise
      }
    })

    await sendMessage(user, 'Join Sunset Clips')

    // Attempt 1: refused -> reason displayed, retry still enabled.
    await user.click(findActionButtons('join')[0])
    await settle(60)
    expect(bodyText()).toContain('Daily cap reached for this account.')
    expect(findActionButtons('join')[0]?.disabled).toBe(false)

    // Attempt 2: thrown -> reason displayed, retry still enabled.
    await user.click(findActionButtons('join')[0])
    await settle(60)
    expect(bodyText()).toMatch(/unreachable|failed|error/i)
    expect(findActionButtons('join')[0]?.disabled).toBe(false)

    // Attempt 3: pending -> success MUST NOT appear before promise resolves.
    await user.click(findActionButtons('join')[0])
    await flushMicrotasks(20)
    const blockBefore = findBlocks('action')[0]?.textContent ?? ''
    expect(blockBefore).not.toMatch(/\b(done|succeeded|marked joined)\b/i)

    // Resolve success -> now success is shown.
    thirdAttempt.resolve({ ok: true })
    await settle(60)
    const blockAfter = findBlocks('action')[0]?.textContent ?? bodyText()
    expect(blockAfter).toMatch(PATTERNS.succeeded)
    expect(bridge.writes.length).toBe(3)
  })

  it('CHAT-9 unknown post outcome shows reason and forbids retrying post_now from that card', async () => {
    const { bridge, user } = await openChat({
      model: () =>
        formatTurnOk({
          reply: 'Ready to post publicly.',
          blocks: [{ type: 'action', action: 'post_now', clip: 'clip_ready_1', account: 'zz_alpha' }]
        }),
      onWrite: () => ({
        ok: true,
        outcome: 'unknown',
        reason: 'YouTube upload timed out; check studio before retrying.',
        clip_id: 'clip_ready_1',
        account_id: 'zz_alpha',
        action: 'post-now',
        dry_run: false,
        post_id: null,
        url: null,
        result: {}
      })
    })

    await sendMessage(user, 'Post Ready Alpha Cut')
    const btn = findActionButtons('post_now')[0]
    expect(btn).toBeTruthy()
    await user.click(btn)
    await settle(60)

    expect(bodyText()).toMatch(/timed out|unknown|check/i)
    expect(bridge.writes.length).toBe(1)

    // Retrying from that card must be forbidden.
    const retryBtn = findActionButtons('post_now')[0]
    if (retryBtn) {
      expect(retryBtn.disabled).toBe(true)
      await user.click(retryBtn).catch(() => undefined)
      await flushMicrotasks(20)
    }
    expect(bridge.writes.length).toBe(1)
  })
})

describe('CHAT-10 Campaign run', () => {
  it('CHAT-10 resolves campaign by id, key, pasted link, exact name, and unique substring, and shows all required fields from D', async () => {
    const queries = [
      'c_vyro_open',
      'vyro:sunset-1',
      'https://vyro.example/campaigns/sunset-clips',
      'Sunset Clips',
      'Sunset'
    ]

    for (const q of queries) {
      cleanup()
      const d = makeRichD()
      d.desk.campaigns![0].blocked = 'Rules could not be read'
      d.desk.expected![0].campaigns![0].blocked = 'Rules could not be read'
      const { user } = await openChat({
        data: d,
        model: () =>
          formatTurnOk({
            reply: `Looked up ${q}.`,
            blocks: [{ type: 'campaign', campaign: q }]
          })
      })

      await sendMessage(user, q)
      const card = findBlocks('campaign')[0]
      expect(card, `Query "${q}" must resolve to a campaign card`).toBeTruthy()
      const txt = card.textContent ?? ''
      expect(txt).toContain('Sunset Clips')
      // Score / profit reading
      expect(txt).toMatch(/88|keep|14\.50|Unknown/i)
      // What blocks it
      expect(txt).toMatch(/Rules could not be read/i)
      // Pay per platform
      expect(txt).toMatch(/4\.50/)
      // Budget left ($5,000 - $1,200 = $3,800)
      expect(txt).toMatch(/3,800/)
      // End date (2027-01-15)
      expect(txt).toMatch(/2027|Jan\s*15/i)
      // Required rules
      expect(txt).toMatch(/#sunset|@sunsetshow/i)
      // Accounts that fit
      expect(txt).toMatch(/AlphaClipsYT|zz_alpha/i)
      // Eligible CHAT-8 action button (join)
      expect(findActionButtons('join', card).length).toBeGreaterThanOrEqual(1)
    }
  })

  it('CHAT-10 ambiguous campaign query lists matches', async () => {
    const { user } = await openChat({
      model: () =>
        formatTurnOk({
          reply: 'Which Alpha Sprint campaign did you mean?',
          blocks: [{ type: 'campaign', campaign: 'Alpha Sprint' }]
        })
    })
    await sendMessage(user, 'Show Alpha Sprint')
    const txt = bodyText()
    expect(txt).toContain('Alpha Sprint East')
    expect(txt).toContain('Alpha Sprint West')
  })

  it('CHAT-10 unmatched pasted link offers add_campaign', async () => {
    const { user: user2 } = await openChat({
      model: () =>
        formatTurnOk({
          reply: 'I did not find that link in your campaigns.',
          blocks: [{ type: 'campaign', campaign: 'https://vyro.example/campaigns/brand-new-999' }]
        })
    })
    await sendMessage(user2, 'https://vyro.example/campaigns/brand-new-999')
    expect(findActionButtons('add_campaign').length).toBeGreaterThanOrEqual(1)
  })

  it('CHAT-10 property: any unmatched pasted https campaign link offers add_campaign', async () => {
    const slugArb = fc.stringMatching(/^[a-z0-9-]{4,14}$/)

    await fc.assert(
      fc.asyncProperty(slugArb, async (slug) => {
        cleanup()
        const url = `https://vyro.example/campaigns/unmatched-${slug}`
        const { user } = await openChat({
          model: () =>
            formatTurnOk({
              reply: 'Not in your list yet.',
              blocks: [{ type: 'campaign', campaign: url }]
            })
        })
        await sendMessage(user, url)
        expect(findActionButtons('add_campaign').length).toBeGreaterThanOrEqual(1)
      }),
      { seed: CHAT_SEED, numRuns: 6 }
    )
  })
})
