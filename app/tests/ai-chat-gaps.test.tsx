// @vitest-environment jsdom
/**
 * Independent real-user tests for Part B gaps in CHAT-6, CHAT-7, CHAT-9, CHAT-10,
 * CHAT-12, CHAT-13, CHAT-16, and CHAT-17 (docs/INVARIANTS.md).
 * Written from the written rules and test kit without reading app/src implementation.
 */
import { cleanup } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  findActionButtons,
  findBlocks,
  findChatNavButton,
  findNewChatButton,
  findRetryButton,
  formatTurnOk,
  noAiInit,
  spacedText
} from './ai-chat-adapter'
import {
  MADE_CLIP,
  answerTo,
  bodyText,
  deferred,
  flushMicrotasks,
  goScreen,
  makeRichD,
  openChat,
  reopenChat,
  sendMessage
} from './ai-chat-kit'
import { settle } from './au/kit'

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

const HARMLESS_WRITES = [
  { action: 'join', block: { type: 'action', action: 'join', campaign: 'c_vyro_open' } },
  { action: 'work', block: { type: 'action', action: 'work', campaign: 'c_left_out' } },
  { action: 'skip', block: { type: 'action', action: 'skip', campaign: 'c_skip_me' } }
] as const

const LOCKING_WRITES = [
  { action: 'make_clips', block: { type: 'action', action: 'make_clips', campaign: 'c_skip_me' } },
  { action: 'queue', block: { type: 'action', action: 'queue', clip: MADE_CLIP, account: 'zz_alpha' } },
  { action: 'post_now', block: { type: 'action', action: 'post_now', clip: 'clip_ready_1', account: 'zz_alpha' } }
] as const

const ALL_WRITES = [...HARMLESS_WRITES, ...LOCKING_WRITES] as const

function visibleTextExcluding(selector: string): string {
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT)
  const parts: string[] = []
  let node = walker.nextNode()
  while (node) {
    const parent = node.parentElement
    if (parent && !parent.closest(selector)) {
      const value = (node.textContent ?? '').trim()
      if (value) parts.push(value)
    }
    node = walker.nextNode()
  }
  return parts.join(' ').replace(/\s+/g, ' ').trim()
}

function elementsAfterMessage(message: string): HTMLElement[] {
  const mine = [...document.body.querySelectorAll<HTMLElement>('*')]
    .filter((el) => el.childElementCount === 0 && el.textContent === message)
    .pop()
  let el: Element | null = mine ?? null
  while (el && !el.nextElementSibling) el = el.parentElement
  const out: HTMLElement[] = []
  for (let next = el?.nextElementSibling; next; next = next.nextElementSibling) {
    out.push(next as HTMLElement)
  }
  return out
}

function zeroBalancePublikInit() {
  return {
    llm: 'publik',
    claude_installed: false,
    setup: { has_gemini_key: false, onboarded: true },
    publik: {
      signed_in: true,
      choice: 'publik',
      provider: 'publik',
      has_gemini_key: false,
      balance_micros: 0,
      plan: { kind: 'none', label: null },
      last_call: {},
      api_url: 'https://publik.example'
    },
    ollama: { running: false, models: [] as string[] }
  }
}

describe('CHAT-9 / CHAT-7 Write timeouts and unknown outcomes', () => {
  it.each(HARMLESS_WRITES)(
    'harmless write "$action" timing out shows its reason and can be retried until it succeeds',
    async ({ action, block }) => {
      let attempt = 0
      const { bridge, user } = await openChat({
        model: () => formatTurnOk({ reply: `Offer ${action}.`, blocks: [block] }),
        onWrite: () => {
          attempt += 1
          if (attempt === 1) {
            return {
              ok: false,
              code: 'timeout',
              outcome: 'unknown',
              error: `Bot timed out on ${action} attempt 1`
            }
          }
          if (attempt === 2) {
            return Promise.reject(new Error(`Request timed out on ${action} attempt 2`))
          }
          return { ok: true }
        }
      })

      await sendMessage(user, `Run ${action}`)
      const card = () => findBlocks('action')[0]
      expect(card()).toBeTruthy()

      // Attempt 1: timeout response with outcome: unknown -> shows reason and stays retryable.
      await user.click(findActionButtons(action)[0])
      await settle(40)
      expect(bridge.writes.length).toBe(1)
      expect(spacedText(card())).toMatch(/timed out|timeout|unknown/i)
      const retry1 = findActionButtons(action)[0]
      expect(retry1, `${action} must remain retryable after timeout`).toBeTruthy()
      expect(retry1.disabled).toBe(false)

      // Attempt 2: thrown timeout error -> shows reason and stays retryable.
      await user.click(retry1)
      await settle(40)
      expect(bridge.writes.length).toBe(2)
      expect(spacedText(card())).toMatch(/timed out|attempt 2/i)
      const retry2 = findActionButtons(action)[0]
      expect(retry2, `${action} must remain retryable after thrown timeout`).toBeTruthy()
      expect(retry2.disabled).toBe(false)

      // Attempt 3: succeeds and locks against further taps.
      await user.click(retry2)
      await settle(40)
      expect(bridge.writes.length).toBe(3)
      expect(spacedText(card())).toMatch(/\b(done|succeeded|marked|joined|works|working|skips|skipped|leaves|saved)\b/i)

      const afterDone = findActionButtons(action)[0]
      if (afterDone) {
        expect(afterDone.disabled).toBe(true)
        await user.click(afterDone).catch(() => undefined)
        await flushMicrotasks(20)
      }
      expect(bridge.writes.length).toBe(3)
    }
  )

  it('post_now with a thrown timeout error settles as unknown and locks with no second write, even if model asks to retry', async () => {
    let turn = 0
    const postBlock = { type: 'action', action: 'post_now', clip: 'clip_ready_1', account: 'zz_alpha' }
    const { bridge, user } = await openChat({
      model: () => {
        turn += 1
        if (turn === 1) return formatTurnOk({ reply: 'Ready to post.', blocks: [postBlock] })
        return formatTurnOk({ reply: 'That timed out, tap it again.', blocks: [postBlock] })
      },
      onWrite: () => Promise.reject(new Error('Request timed out after upload started'))
    })

    await sendMessage(user, 'Post Ready Alpha Cut')
    await user.click(findActionButtons('post_now')[0])
    await settle(40)
    expect(bridge.writes.length).toBe(1)

    const card = findBlocks('action')[0]
    expect(spacedText(card)).toMatch(/unknown|not be sent again|timed out/i)

    const again = findActionButtons('post_now')[0]
    if (again) {
      expect(again.disabled).toBe(true)
      await user.click(again).catch(() => undefined)
      await flushMicrotasks(20)
    }
    expect(bridge.writes.length).toBe(1)

    // CHAT-7: model text cannot settle an unknown outcome or unlock a second write.
    await sendMessage(user, 'Try offering post_now again')
    for (const b of findActionButtons('post_now')) {
      expect(b.disabled).toBe(true)
      await user.click(b).catch(() => undefined)
      await flushMicrotasks(20)
    }
    expect(bridge.writes.length).toBe(1)
  })

  it.each(LOCKING_WRITES)(
    'publish/credit write "$action" returning outcome "unknown" shows reason and locks with no second write',
    async ({ action, block }) => {
      const { bridge, user } = await openChat({
        model: () => formatTurnOk({ reply: `Offer ${action}.`, blocks: [block] }),
        onWrite: () => ({
          ok: false,
          outcome: 'unknown',
          error: `Connection dropped mid-${action}`,
          reason: `Connection dropped mid-${action}`
        })
      })

      await sendMessage(user, `Run ${action}`)
      const btn = findActionButtons(action)[0]
      expect(btn, `Eligible ${action} button must be drawn`).toBeTruthy()

      await user.click(btn)
      await settle(40)
      expect(bridge.writes.length).toBe(1)

      const card = findBlocks('action')[0]
      expect(spacedText(card)).toMatch(/connection dropped|unknown|may have|not be sent again/i)

      const again = findActionButtons(action)[0]
      if (again) {
        expect(again.disabled, `${action} must lock on unknown outcome (CHAT-9)`).toBe(true)
        await user.click(again).catch(() => undefined)
        await flushMicrotasks(20)
      }
      expect(bridge.writes.length).toBe(1)
    }
  )

  it.each(LOCKING_WRITES)(
    'publish/credit write "$action" returning code "timeout" settles as unknown and locks with no second write',
    async ({ action, block }) => {
      const { bridge, user } = await openChat({
        model: () => formatTurnOk({ reply: `Offer ${action}.`, blocks: [block] }),
        onWrite: () => ({
          ok: false,
          code: 'timeout',
          error: `Timed out waiting for ${action} confirmation`
        })
      })

      await sendMessage(user, `Timeout test for ${action}`)
      const btn = findActionButtons(action)[0]
      expect(btn).toBeTruthy()

      await user.click(btn)
      await settle(40)
      expect(bridge.writes.length).toBe(1)

      const card = findBlocks('action')[0]
      expect(spacedText(card)).toMatch(/timed out|timeout|unknown|not be sent again/i)

      const retryBtn = findActionButtons(action)[0]
      if (retryBtn) {
        expect(retryBtn.disabled, `${action} must lock after timeout (CHAT-9)`).toBe(true)
        await user.click(retryBtn).catch(() => undefined)
        await flushMicrotasks(20)
      }
      expect(bridge.writes.length).toBe(1)
    }
  )
})

describe('CHAT-17 / CHAT-16 / CHAT-7 Tap locks survive New chat and close/reopen', () => {
  it.each(ALL_WRITES)(
    'running tap for "$action" stays locked after New chat and after closing and reopening chat',
    async ({ action, block }) => {
      const never = deferred<unknown>()
      const { bridge, user } = await openChat({
        model: () => formatTurnOk({ reply: `Offer ${action}.`, blocks: [block] }),
        onWrite: () => never.promise
      })

      await sendMessage(user, `Start ${action}`)
      await user.click(findActionButtons(action)[0])
      await settle(40)
      expect(bridge.writes.length).toBe(1)

      // 1. Close chat (navigate to Home) and reopen Chat -> still locked.
      await goScreen(user, 'Home')
      await user.click(findChatNavButton()!)
      await settle(40)
      for (const b of findActionButtons(action)) {
        expect(b.disabled).toBe(true)
        await user.click(b).catch(() => undefined)
        await flushMicrotasks(20)
      }
      expect(bridge.writes.length).toBe(1)

      // 2. Click "New chat" and re-offer the exact same action -> still locked.
      const newBtn = findNewChatButton()
      expect(newBtn).not.toBeNull()
      await user.click(newBtn!)
      await settle(40)

      await sendMessage(user, `Re-offer ${action} after new chat`)
      for (const b of findActionButtons(action)) {
        expect(b.disabled, `running ${action} must stay locked after New chat`).toBe(true)
        await user.click(b).catch(() => undefined)
        await flushMicrotasks(20)
      }
      expect(bridge.writes.length).toBe(1)

      // 3. Full restart (close and reopen app/chat) -> still locked.
      const reopened = await reopenChat(bridge, {
        data: makeRichD(),
        model: () => formatTurnOk({ reply: `Re-offer ${action} after restart.`, blocks: [block] })
      })
      await sendMessage(reopened.user, `Offer ${action} after restart`)
      for (const b of findActionButtons(action)) {
        expect(b.disabled, `running ${action} must stay locked after restart`).toBe(true)
        await reopened.user.click(b).catch(() => undefined)
        await flushMicrotasks(20)
      }
      expect(reopened.bridge.writes.length).toBe(0)
    }
  )

  it('unknown post_now tap (from unknown outcome) stays locked after New chat and after closing and reopening chat', async () => {
    const block = { type: 'action', action: 'post_now', clip: 'clip_ready_1', account: 'zz_alpha' }
    const { bridge, user } = await openChat({
      model: () => formatTurnOk({ reply: 'Offer post_now.', blocks: [block] }),
      onWrite: () => ({
        ok: false,
        outcome: 'unknown',
        error: 'Upload dropped mid-request',
        reason: 'Upload dropped mid-request'
      })
    })

    await sendMessage(user, 'Trigger unknown post_now')
    await user.click(findActionButtons('post_now')[0])
    await settle(40)
    expect(bridge.writes.length).toBe(1)

    // 1. Navigate away and back to Chat -> stays locked.
    await goScreen(user, 'Home')
    await user.click(findChatNavButton()!)
    await settle(40)
    for (const b of findActionButtons('post_now')) {
      expect(b.disabled).toBe(true)
      await user.click(b).catch(() => undefined)
      await flushMicrotasks(20)
    }
    expect(bridge.writes.length).toBe(1)

    // 2. New chat and re-offer same action -> stays locked.
    await user.click(findNewChatButton()!)
    await settle(40)
    await sendMessage(user, 'Re-offer unknown post_now')
    for (const b of findActionButtons('post_now')) {
      expect(b.disabled, 'unknown post_now must stay locked after New chat').toBe(true)
      await user.click(b).catch(() => undefined)
      await flushMicrotasks(20)
    }
    expect(bridge.writes.length).toBe(1)

    // 3. Full restart -> stays locked in restored history and in a fresh turn.
    const reopened = await reopenChat(bridge, {
      data: makeRichD(),
      model: () => formatTurnOk({ reply: 'Re-offer after restart.', blocks: [block] })
    })
    await sendMessage(reopened.user, 'Offer unknown post_now after restart')
    for (const b of findActionButtons('post_now')) {
      expect(b.disabled, 'unknown post_now must stay locked after restart').toBe(true)
      await reopened.user.click(b).catch(() => undefined)
      await flushMicrotasks(20)
    }
    expect(reopened.bridge.writes.length).toBe(0)
  })

  it.each(LOCKING_WRITES)(
    'unknown tap for "$action" (settled unknown after restart mid-write) stays locked after New chat and after closing and reopening chat',
    async ({ action, block }) => {
      const never = deferred<unknown>()
      const { bridge, user } = await openChat({
        model: () => formatTurnOk({ reply: `Offer ${action}.`, blocks: [block] }),
        onWrite: () => never.promise
      })

      await sendMessage(user, `Start ${action} before crash`)
      await user.click(findActionButtons(action)[0])
      await settle(40)
      expect(bridge.writes.length).toBe(1)

      // Restart while in flight -> settles as unknown on screen.
      const re1 = await reopenChat(bridge, {
        data: makeRichD(),
        model: () => formatTurnOk({ reply: `Re-offer ${action}.`, blocks: [block] })
      })
      const card = findBlocks('action')[0]
      expect(spacedText(card)).toMatch(/not known|unknown|not be sent again/i)

      // Navigate away and back -> stays locked.
      await goScreen(re1.user, 'Home')
      await re1.user.click(findChatNavButton()!)
      await settle(40)
      for (const b of findActionButtons(action)) {
        expect(b.disabled).toBe(true)
        await re1.user.click(b).catch(() => undefined)
        await flushMicrotasks(20)
      }
      expect(re1.bridge.writes.length).toBe(0)

      // Click New chat and re-offer the same action -> stays locked.
      await re1.user.click(findNewChatButton()!)
      await settle(40)
      await sendMessage(re1.user, `Re-offer unknown ${action} after new chat`)
      for (const b of findActionButtons(action)) {
        expect(b.disabled, `unknown ${action} must stay locked after New chat`).toBe(true)
        await re1.user.click(b).catch(() => undefined)
        await flushMicrotasks(20)
      }
      expect(re1.bridge.writes.length).toBe(0)

      // Close and reopen again -> still locked.
      const re2 = await reopenChat(re1.bridge, {
        data: makeRichD(),
        model: () => formatTurnOk({ reply: `Re-offer ${action} second restart.`, blocks: [block] })
      })
      await sendMessage(re2.user, `Offer ${action} after second restart`)
      for (const b of findActionButtons(action)) {
        expect(b.disabled, `unknown ${action} must stay locked after second restart`).toBe(true)
        await re2.user.click(b).catch(() => undefined)
        await flushMicrotasks(20)
      }
      expect(re2.bridge.writes.length).toBe(0)
    }
  )

  it.each(ALL_WRITES)(
    'done tap for "$action" stays locked after New chat and after closing and reopening chat',
    async ({ action, block }) => {
      const { bridge, user } = await openChat({
        model: () => formatTurnOk({ reply: `Offer ${action}.`, blocks: [block] })
      })

      await sendMessage(user, `Complete ${action}`)
      await user.click(findActionButtons(action)[0])
      await settle(40)
      expect(bridge.writes.length).toBe(1)

      // 1. Close chat (navigate to Home) and reopen Chat -> stays locked.
      await goScreen(user, 'Home')
      await user.click(findChatNavButton()!)
      await settle(40)
      for (const b of findActionButtons(action)) {
        expect(b.disabled).toBe(true)
        await user.click(b).catch(() => undefined)
        await flushMicrotasks(20)
      }
      expect(bridge.writes.length).toBe(1)

      // 2. Click "New chat" and re-offer the same action -> stays locked.
      await user.click(findNewChatButton()!)
      await settle(40)
      await sendMessage(user, `Re-offer done ${action}`)
      for (const b of findActionButtons(action)) {
        expect(b.disabled, `done ${action} must stay locked after New chat`).toBe(true)
        await user.click(b).catch(() => undefined)
        await flushMicrotasks(20)
      }
      expect(bridge.writes.length).toBe(1)

      // 3. Full restart (close and reopen chat) -> stays locked.
      const reopened = await reopenChat(bridge, {
        data: makeRichD(),
        model: () => formatTurnOk({ reply: `Re-offer done ${action} after restart.`, blocks: [block] })
      })
      await sendMessage(reopened.user, `Offer done ${action} after restart`)
      for (const b of findActionButtons(action)) {
        expect(b.disabled, `done ${action} must stay locked after restart`).toBe(true)
        await reopened.user.click(b).catch(() => undefined)
        await flushMicrotasks(20)
      }
      expect(reopened.bridge.writes.length).toBe(0)
    }
  )
})

describe('CHAT-6 / CHAT-15 Read tool call limit of 12 per turn across rounds and reset on next message', () => {
  it('runs at most 12 reads across all rounds of one turn, returns limit errors past 12, and resets count on the next message', async () => {
    let turn1Calls = 0
    let turn2Calls = 0
    let inTurn2 = false
    let turn1Round2ToolText = ''
    let turn1Round3ToolText = ''
    let turn2Round2ToolText = ''
    let turn2Round3ToolText = ''

    const { bridge, user } = await openChat({
      model: (args) => {
        if (!inTurn2) {
          turn1Calls += 1
          if (turn1Calls === 1) {
            // Round 1: 7 reads (cumulative: 7 <= 12).
            return formatTurnOk({
              reply: '',
              tool_calls: [
                { name: 'overview', args: {} },
                { name: 'money', args: {} },
                { name: 'accounts', args: {} },
                { name: 'campaigns', args: { filter: 'all' } },
                { name: 'campaign', args: { query: 'Sunset Clips' } },
                { name: 'clips', args: { state: 'ready' } },
                { name: 'views', args: { days: 7 } }
              ],
              blocks: []
            })
          }
          if (turn1Calls === 2) {
            turn1Round2ToolText = args.messages.slice(-2).map((m) => m.content).join('\n')
            // Round 2: 8 reads -> first 5 are reads #8..#12 (must run), last 3 are #13..#15 (must error with limit).
            return formatTurnOk({
              reply: '',
              tool_calls: [
                { name: 'money', args: {} },
                { name: 'accounts', args: {} },
                { name: 'clips', args: { state: 'ready' } },
                { name: 'views', args: { days: 7 } },
                { name: 'campaign', args: { query: 'Sunset Clips' } },
                // Past the limit of 12 reads in one turn:
                { name: 'campaign', args: { query: 'Night Owl Pod' } },
                { name: 'campaign', args: { query: 'Morning Brew Show' } },
                { name: 'campaign', args: { query: 'Alpha Sprint East' } }
              ],
              blocks: []
            })
          }
          // Round 3 (last allowed model call in turn 1).
          turn1Round3ToolText = args.messages[args.messages.length - 1]?.content ?? ''
          return formatTurnOk({
            reply: 'Turn 1 finished.',
            // CHAT-6: calls in the last allowed model reply must not run.
            tool_calls: [{ name: 'money', args: {} }],
            blocks: [{ type: 'money' }]
          })
        }

        // Turn 2: fresh count starts at 0.
        turn2Calls += 1
        if (turn2Calls === 1) {
          // 12 reads in Round 1 of Turn 2: all 12 must succeed (count reset on new message).
          return formatTurnOk({
            reply: '',
            tool_calls: [
              { name: 'campaign', args: { query: 'Night Owl Pod' } },
              { name: 'overview', args: {} },
              { name: 'money', args: {} },
              { name: 'accounts', args: {} },
              { name: 'clips', args: { state: 'ready' } },
              { name: 'views', args: { days: 7 } },
              { name: 'overview', args: {} },
              { name: 'money', args: {} },
              { name: 'accounts', args: {} },
              { name: 'clips', args: { state: 'ready' } },
              { name: 'views', args: { days: 7 } },
              { name: 'campaign', args: { query: 'Morning Brew Show' } }
            ],
            blocks: []
          })
        }
        if (turn2Calls === 2) {
          turn2Round2ToolText = args.messages[args.messages.length - 1]?.content ?? ''
          // Read #13 in Turn 2 must hit the 12-read limit again.
          return formatTurnOk({
            reply: '',
            tool_calls: [{ name: 'campaign', args: { query: 'Alpha Sprint West' } }],
            blocks: []
          })
        }
        turn2Round3ToolText = args.messages[args.messages.length - 1]?.content ?? ''
        return formatTurnOk({
          reply: 'Turn 2 finished.',
          tool_calls: [],
          blocks: []
        })
      }
    })

    // Turn 1
    await sendMessage(user, 'First multi-round read turn')
    expect(turn1Calls).toBe(3)
    expect(bridge.modelCalls.length).toBe(3)
    expect(bridge.writes.length).toBe(0)
    expect(bodyText()).toContain('Turn 1 finished.')

    // Round 1's 7 reads all ran with real data.
    expect(turn1Round2ToolText).toMatch(/41\.25/)
    expect(turn1Round2ToolText).toMatch(/Sunset Clips/)

    // Round 2's first 5 reads (#8..#12) ran with real data.
    expect(turn1Round3ToolText).toMatch(/41\.25/)
    expect(turn1Round3ToolText).toMatch(/GammaTok|zz_gamma/)
    expect(turn1Round3ToolText).toMatch(/Ready Alpha Cut/)
    expect(turn1Round3ToolText).toMatch(/12400|15400/)
    expect(turn1Round3ToolText).toMatch(/Sunset Clips/)

    // Round 2's last 3 reads (#13..#15) did NOT execute and got limit errors instead.
    expect(turn1Round3ToolText).not.toContain('Skipped by owner')
    expect(turn1Round3ToolText).not.toContain('clipster:night-owl')
    expect(turn1Round3ToolText).not.toContain('cr:brew-1')
    expect(turn1Round3ToolText).not.toContain('vyro:alpha-east')
    const limitMatches = turn1Round3ToolText.match(/limit|12|too many|cap|exceeded/gi) ?? []
    expect(limitMatches.length, 'Calls past 12 must receive an error result mentioning the limit').toBeGreaterThanOrEqual(3)

    // Turn 2: next user message starts a new read count of 0.
    inTurn2 = true
    await sendMessage(user, 'Second turn with fresh read budget')
    expect(turn2Calls).toBe(3)
    expect(bridge.writes.length).toBe(0)
    expect(bodyText()).toContain('Turn 2 finished.')

    // All 12 reads of Turn 2 Round 1 executed with real data (both #1 Night Owl Pod and #12 Morning Brew Show).
    expect(turn2Round2ToolText).toContain('Skipped by owner')
    expect(turn2Round2ToolText).toMatch(/Morning Brew Show/)
    expect(turn2Round2ToolText).toMatch(/7500|cr:brew-1/)
    expect(turn2Round2ToolText).not.toMatch(/limit|too many|exceeded/i)

    // Call #13 in Turn 2 Round 2 did NOT execute and got a limit error.
    expect(turn2Round3ToolText).not.toContain('vyro:alpha-west')
    expect(turn2Round3ToolText).toMatch(/limit|12|too many|cap|exceeded/i)
  })
})

describe('CHAT-12 Zero-balance Publik wallet and non-running Ollama are not usable engines', () => {
  it.each([
    ['Publik wallet with zero balance', zeroBalancePublikInit(), { running: false, models: [] as string[] }],
    ['Ollama chosen while not running', { ...noAiInit(), llm: 'ollama' }, { running: false, models: ['llama3:latest'] }]
  ])(
    '%s offers to connect an AI engine, makes 0 model calls, and answers all CHAT-12 typed requests from D',
    async (_label, init, ollama) => {
      const { bridge, user } = await openChat({ init, ollama })

      // Opening chat shows overview, explains no usable engine outside button text, offers connect_ai, 0 model calls.
      expect(bridge.modelCalls.length).toBe(0)
      expect(findBlocks('overview').length).toBeGreaterThanOrEqual(1)
      expect(findActionButtons('connect_ai').length).toBeGreaterThanOrEqual(1)
      expect(visibleTextExcluding('button')).toMatch(
        /no (usable )?(ai|model|engine)|not (set up|connected|available|ready|running)|without ai|zero|balance|connect.*ai/i
      )

      // 1. Bare campaign name (CHAT-12: a message that is only a campaign's name).
      const beforeCards = findBlocks('campaign').length
      await sendMessage(user, 'Sunset Clips')
      const afterCards = findBlocks('campaign')
      expect(afterCards.length).toBe(beforeCards + 1)
      const campTxt = spacedText(afterCards[afterCards.length - 1])
      expect(campTxt).toContain('Sunset Clips')
      expect(campTxt).toMatch(/4\.50/)
      expect(campTxt).toMatch(/3,800/)
      expect(campTxt).toContain('Join on Vyro first')
      expect(bridge.modelCalls.length).toBe(0)

      // 2. Money
      await sendMessage(user, 'How much money have I earned?')
      expect(answerTo('How much money have I earned?')).toMatch(/41\.25|99(\.00)?/)
      expect(bridge.modelCalls.length).toBe(0)

      // 3. Accounts
      await sendMessage(user, 'Show my accounts')
      const accountsAns = answerTo('Show my accounts')
      expect(accountsAns).toMatch(/AlphaClipsYT|zz_alpha/)
      expect(accountsAns).toMatch(/BetaReelsIG|zz_beta/)
      expect(bridge.modelCalls.length).toBe(0)

      // 4. Views
      await sendMessage(user, 'How are my views?')
      expect(answerTo('How are my views?')).toMatch(/12,400|15,400|18,600/)
      expect(bridge.modelCalls.length).toBe(0)

      // 5. Clips
      await sendMessage(user, 'Show my clips')
      expect(answerTo('Show my clips')).toMatch(/Ready Alpha Cut|Top Sunset Moment/)
      expect(bridge.modelCalls.length).toBe(0)

      // 6. What needs the owner
      await sendMessage(user, 'What needs me?')
      expect(answerTo('What needs me?')).toMatch(/BetaReelsIG|zz_beta|sign in|login/i)
      expect(bridge.modelCalls.length).toBe(0)
    }
  )
})

describe('CHAT-13 Failed read of bot data shows failed step and Try again, never stale numbers as fresh', () => {
  it('failed bot read marks a failed step, shows Try again, hides cached numbers in the failed answer, and Try again re-runs once bot is readable', async () => {
    const d = makeRichD()
    d.desk.money = {
      approved_net_usd: 13.37,
      approved_posts: 1,
      approved_posts_read: 1,
      pending_net_usd: 11.11,
      pending_posts: 1,
      pending_posts_read: 1,
      synced_at: new Date().toISOString()
    }
    d.desk.earnings = {
      ...d.desk.earnings!,
      paid_usd: 42.42,
      est_usd: 19.19
    }

    const { bridge, user } = await openChat({
      data: d,
      model: (args) => {
        const last = args.messages[args.messages.length - 1]?.content ?? ''
        if (!last.includes('TOOL_RESULTS')) {
          return formatTurnOk({
            reply: '',
            tool_calls: [{ name: 'money', args: {} }],
            blocks: []
          })
        }
        if (/error/i.test(last)) {
          return formatTurnOk({
            reply: 'Could not read your money right now.',
            tool_calls: [],
            blocks: []
          })
        }
        return formatTurnOk({
          reply: 'Money read succeeded on retry.',
          tool_calls: [],
          blocks: [{ type: 'money' }]
        })
      }
    })

    bridge.setDeskError('Bot status file unreadable (EIO)')
    const question = 'Check my money step failure'
    await sendMessage(user, question)
    await settle(60)

    const answerNodes = elementsAfterMessage(question)
    const answerTxt = answerNodes.map((n) => spacedText(n)).join(' ')
    expect(answerTxt).toMatch(/failed/i)
    expect(answerTxt).toMatch(/unreadable|could not be read|error/i)
    expect(answerTxt).not.toContain('13.37')
    expect(answerTxt).not.toContain('42.42')
    const retryBtn = findRetryButton()
    expect(retryBtn, 'Failed bot read must show Try again').not.toBeNull()

    bridge.setDeskError(null)
    await user.click(retryBtn!)
    await settle(60)

    const afterRetryTxt = elementsAfterMessage(question).map((n) => spacedText(n)).join(' ')
    expect(afterRetryTxt).toContain('Money read succeeded on retry.')
    expect(afterRetryTxt).toMatch(/13\.37/)
    expect(afterRetryTxt).toMatch(/42\.42/)
  })

  it('failed bot read marks a failed step, shows Try again, never shows old numbers, and Try again loads fresh numbers once bot recovers', async () => {
    const staleD = makeRichD()
    staleD.desk.money = {
      approved_net_usd: 13.37,
      approved_posts: 1,
      approved_posts_read: 1,
      pending_net_usd: 11.11,
      pending_posts: 1,
      pending_posts_read: 1,
      synced_at: new Date().toISOString()
    }
    staleD.desk.earnings = {
      ...staleD.desk.earnings!,
      paid_usd: 42.42,
      est_usd: 19.19
    }

    const { bridge, user } = await openChat({
      data: staleD,
      model: (args) => {
        const last = args.messages[args.messages.length - 1]?.content ?? ''
        if (!last.includes('TOOL_RESULTS')) {
          return formatTurnOk({
            reply: '',
            tool_calls: [{ name: 'money', args: {} }],
            blocks: []
          })
        }
        if (/error/i.test(last)) {
          return formatTurnOk({
            reply: 'I could not read your latest money from the bot.',
            tool_calls: [],
            blocks: []
          })
        }
        return formatTurnOk({
          reply: 'Here are your fresh earnings.',
          tool_calls: [],
          blocks: [{ type: 'money' }]
        })
      }
    })

    // Confirm initial overview loaded staleD while bot was healthy.
    expect(bodyText()).toMatch(/13\.37|42\.42/)

    // Now reading the bot's data fails.
    bridge.setDeskError('Bot status file unreadable (EIO)')
    const question = 'Check my latest money right now'
    await sendMessage(user, question)
    await settle(60)

    const answerNodes = elementsAfterMessage(question)
    expect(answerNodes.length, 'Failed read turn must render an answer area').toBeGreaterThan(0)
    const answerTxt = answerNodes.map((n) => spacedText(n)).join(' ')

    // Must mark a failed step and show an error line with Try again.
    expect(answerTxt).toMatch(/failed/i)
    expect(answerTxt).toMatch(/unreadable|could not be read|error/i)

    const retryBtn = findRetryButton()
    expect(retryBtn, 'Failed bot read must show a Try again button').not.toBeNull()

    // Never show old numbers from staleD as if fresh in the failed answer.
    expect(answerTxt).not.toContain('13.37')
    expect(answerTxt).not.toContain('42.42')
    expect(answerTxt).not.toContain('19.19')
    expect(answerTxt).not.toContain('11.11')
    expect(answerNodes.some((n) => n.matches('[data-block="money"]') || n.querySelector('[data-block="money"]'))).toBe(false)

    // Restore bot with fresh new numbers and click Try again.
    const freshD = makeRichD()
    freshD.desk.money = {
      approved_net_usd: 88.64,
      approved_posts: 2,
      approved_posts_read: 2,
      pending_net_usd: 22.5,
      pending_posts: 1,
      pending_posts_read: 1,
      synced_at: new Date().toISOString()
    }
    freshD.desk.earnings = {
      ...freshD.desk.earnings!,
      paid_usd: 315.0,
      est_usd: 64.2
    }
    bridge.setDeskError(null)
    bridge.setData(freshD)

    await user.click(retryBtn!)
    await settle(60)

    const afterRetryNodes = elementsAfterMessage(question)
    const afterRetryTxt = afterRetryNodes.map((n) => spacedText(n)).join(' ')
    expect(afterRetryTxt).toMatch(/88\.64/)
    expect(afterRetryTxt).toMatch(/315(\.00)?/)
    expect(afterRetryTxt).not.toContain('13.37')
    expect(afterRetryTxt).not.toContain('42.42')
  })

  it('when the bot is unreadable from the start, Try again succeeds once the bot can be read again', async () => {
    const freshD = makeRichD()
    freshD.desk.money = {
      approved_net_usd: 88.64,
      approved_posts: 2,
      approved_posts_read: 2,
      pending_net_usd: 22.5,
      pending_posts: 1,
      pending_posts_read: 1,
      synced_at: new Date().toISOString()
    }
    freshD.desk.earnings = {
      ...freshD.desk.earnings!,
      paid_usd: 315.0,
      est_usd: 64.2
    }

    const { bridge, user } = await openChat({
      data: freshD,
      deskError: 'Bot offline at start',
      model: (args) => {
        const last = args.messages[args.messages.length - 1]?.content ?? ''
        if (!last.includes('TOOL_RESULTS')) {
          return formatTurnOk({
            reply: '',
            tool_calls: [{ name: 'money', args: {} }],
            blocks: []
          })
        }
        if (/error/i.test(last)) {
          return formatTurnOk({
            reply: 'Could not reach the bot.',
            tool_calls: [],
            blocks: []
          })
        }
        return formatTurnOk({
          reply: 'Bot is back online.',
          tool_calls: [],
          blocks: [{ type: 'money' }]
        })
      }
    })

    const question = 'Check my money after startup outage'
    await sendMessage(user, question)
    await settle(60)

    const failedTxt = elementsAfterMessage(question).map((n) => spacedText(n)).join(' ')
    expect(failedTxt).toMatch(/failed/i)
    expect(failedTxt).not.toContain('88.64')
    expect(failedTxt).not.toContain('315')
    const retryBtn = findRetryButton()
    expect(retryBtn, 'Failed read from startup outage must offer Try again').not.toBeNull()

    // Bot becomes readable again -> clicking Try again must succeed with fresh data.
    bridge.setDeskError(null)
    await user.click(retryBtn!)
    await settle(60)

    const recoveredTxt = elementsAfterMessage(question).map((n) => spacedText(n)).join(' ')
    expect(recoveredTxt).toMatch(/88\.64/)
    expect(recoveredTxt).toMatch(/315(\.00)?/)
  })

  it('even if the model returns a money block after a failed bot read in the same turn, the chat never draws stale numbers as fresh', async () => {
    const staleD = makeRichD()
    staleD.desk.money = {
      approved_net_usd: 13.37,
      approved_posts: 1,
      approved_posts_read: 1,
      pending_net_usd: 11.11,
      pending_posts: 1,
      pending_posts_read: 1,
      synced_at: new Date().toISOString()
    }
    staleD.desk.earnings = {
      ...staleD.desk.earnings!,
      paid_usd: 42.42,
      est_usd: 19.19
    }

    let round = 0
    const { bridge, user } = await openChat({
      data: staleD,
      model: () => {
        round += 1
        if (round === 1) {
          return formatTurnOk({
            reply: '',
            tool_calls: [{ name: 'money', args: {} }],
            blocks: []
          })
        }
        return formatTurnOk({
          reply: 'Showing money.',
          tool_calls: [],
          blocks: [{ type: 'money' }]
        })
      }
    })

    bridge.setDeskError('Bot status file unreadable (EIO)')
    const question = 'Show my fresh money'
    await sendMessage(user, question)
    await settle(60)

    const answerTxt = elementsAfterMessage(question).map((n) => spacedText(n)).join(' ')
    expect(answerTxt).toMatch(/failed/i)
    expect(findRetryButton()).not.toBeNull()
    expect(answerTxt, 'Stale cached numbers must not be rendered as fresh after a failed bot read').not.toContain('13.37')
    expect(answerTxt, 'Stale cached numbers must not be rendered as fresh after a failed bot read').not.toContain('42.42')
  })

  it('failed bot read in local (no-AI) mode shows a failed step and Try again instead of stale numbers as fresh', async () => {
    const staleD = makeRichD()
    staleD.desk.money = {
      approved_net_usd: 13.37,
      approved_posts: 1,
      approved_posts_read: 1,
      pending_net_usd: 11.11,
      pending_posts: 1,
      pending_posts_read: 1,
      synced_at: new Date().toISOString()
    }
    staleD.desk.earnings = {
      ...staleD.desk.earnings!,
      paid_usd: 42.42,
      est_usd: 19.19
    }

    const { bridge, user } = await openChat({
      data: staleD,
      init: noAiInit(),
      ollama: { running: false, models: [] }
    })

    bridge.setDeskError('Bot daemon offline')
    const question = 'How much money have I earned?'
    await sendMessage(user, question)
    await settle(60)

    const answerTxt = elementsAfterMessage(question).map((n) => spacedText(n)).join(' ')
    expect(answerTxt).toMatch(/failed|error|offline|could not|couldn't/i)
    expect(answerTxt).not.toContain('13.37')
    expect(answerTxt).not.toContain('42.42')

    const retryBtn = findRetryButton()
    expect(retryBtn, 'Local failed read must show Try again').not.toBeNull()

    const freshD = makeRichD()
    freshD.desk.money = {
      approved_net_usd: 91.25,
      approved_posts: 3,
      approved_posts_read: 3,
      pending_net_usd: 5.0,
      pending_posts: 0,
      pending_posts_read: 0,
      synced_at: new Date().toISOString()
    }
    freshD.desk.earnings = {
      ...freshD.desk.earnings!,
      paid_usd: 400.0,
      est_usd: 91.25
    }
    bridge.setDeskError(null)
    bridge.setData(freshD)

    await user.click(retryBtn!)
    await settle(60)

    const afterRetryTxt = elementsAfterMessage(question).map((n) => spacedText(n)).join(' ')
    expect(afterRetryTxt).toMatch(/91\.25|400(\.00)?/)
    expect(afterRetryTxt).not.toContain('13.37')
    expect(afterRetryTxt).not.toContain('42.42')
    expect(bridge.modelCalls.length).toBe(0)
  })
})

describe('CHAT-10 Campaign card names what blocks the campaign when the bot gives a blocker', () => {
  it('names a campaign-level blocker from desk.campaigns[].blocked without duplicating it into desk.expected', async () => {
    const d = makeRichD()
    d.desk.campaigns![2].blocked = 'Needs 10,000 YouTube subscribers first'

    const { user } = await openChat({
      data: d,
      model: () =>
        formatTurnOk({
          reply: 'Here is Night Owl Pod.',
          blocks: [{ type: 'campaign', campaign: 'c_left_out' }]
        })
    })

    await sendMessage(user, 'Check Night Owl Pod')
    const card = findBlocks('campaign')[0]
    expect(card).toBeTruthy()
    const txt = spacedText(card)
    expect(txt).toContain('Night Owl Pod')
    expect(txt).toContain('Needs 10,000 YouTube subscribers first')
  })

  it('names a per-account blocker from desk.expected[].campaigns[].blocked when campaign-level blocked is absent', async () => {
    const d = makeRichD()
    d.desk.campaigns![1].blocked = undefined
    d.desk.expected![0].campaigns![1].blocked = 'Account daily cap reached on YouTube'

    const { user } = await openChat({
      data: d,
      model: () =>
        formatTurnOk({
          reply: 'Here is Morning Brew Show.',
          blocks: [{ type: 'campaign', campaign: 'c_skip_me' }]
        })
    })

    await sendMessage(user, 'Check Morning Brew Show')
    const card = findBlocks('campaign')[0]
    expect(card).toBeTruthy()
    const txt = spacedText(card)
    expect(txt).toContain('Morning Brew Show')
    expect(txt).toContain('Account daily cap reached on YouTube')
  })

  it('updates the displayed blocker when D changes and omits blocker text when unblocked', async () => {
    const d = makeRichD()
    d.desk.campaigns![0].blocked = 'Verify tax form on Vyro'

    const { bridge, user } = await openChat({
      data: d,
      model: () =>
        formatTurnOk({
          reply: 'Here is Sunset Clips.',
          blocks: [{ type: 'campaign', campaign: 'c_vyro_open' }]
        })
    })

    await sendMessage(user, 'Check Sunset Clips')
    expect(spacedText(findBlocks('campaign')[0])).toContain('Verify tax form on Vyro')

    // Reopen with blocker cleared in D -> card must no longer show the old blocker.
    const dClear = makeRichD()
    dClear.desk.campaigns![0].blocked = undefined
    await reopenChat(bridge, { data: dClear })
    const cards = findBlocks('campaign')
    expect(cards.length).toBeGreaterThanOrEqual(1)
    expect(spacedText(cards[0])).not.toContain('Verify tax form on Vyro')
  })
})
