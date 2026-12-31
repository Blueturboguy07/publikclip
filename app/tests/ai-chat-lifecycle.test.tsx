// @vitest-environment jsdom
/**
 * Specification-derived tests for CHAT-12 through CHAT-17, CHAT-19, and CHAT-20 (docs/INVARIANTS.md).
 * Fixed fast-check seed: 20261229.
 */
import { existsSync, readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { cleanup, fireEvent, screen } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  PATTERNS,
  corruptedLoadResponse,
  findActionButtons,
  findBlocks,
  findComposer,
  findNewChatButton,
  findRetryButton,
  findStopButton,
  formatTurnError,
  formatTurnOk,
  noAiInit
} from './ai-chat-adapter'
import {
  CHAT_SEED,
  answerTo,
  bodyText,
  deferred,
  flushMicrotasks,
  makeRichD,
  openChat,
  reopenChat,
  sendMessage
} from './ai-chat-kit'
import { settle, tab } from './au/kit'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('CHAT-12 No AI', () => {
  it.each([
    ['publik not connected', noAiInit()],
    ['Claude Code chosen but not installed', { ...noAiInit(), llm: 'claude' }],
    ['Gemini chosen with no key', { ...noAiInit(), llm: 'gemini' }]
  ])('CHAT-12 (%s) explains no usable AI engine, offers connect_ai, and answers overview, campaign, money, accounts, views, clips, and needs-owner locally with 0 model calls', async (_name, init) => {
    const { bridge, user } = await openChat({
      init,
      ollama: { running: false, models: [] }
    })

    expect(bridge.modelCalls.length).toBe(0)
    expect(bodyText()).toMatch(PATTERNS.noAi)
    expect(findActionButtons('connect_ai').length).toBeGreaterThanOrEqual(1)
    expect(findBlocks('overview').length).toBeGreaterThanOrEqual(1)

    const localChecks: [string, RegExp][] = [
      ['Tell me about Sunset Clips', /Sunset Clips/i],
      ['How much money have I earned?', /41\.25|99(\.00)?/],
      ['Show my accounts', /AlphaClipsYT|BetaReelsIG|zz_alpha/i],
      ['How are my views?', /12,400|15,400|views/i],
      ['Show my clips', /Ready Alpha Cut|Top Sunset Moment/i],
      ['What needs me?', /BetaReelsIG|zz_beta|sign in|login/i]
    ]

    for (const [question, expected] of localChecks) {
      await sendMessage(user, question)
      expect(answerTo(question)).toMatch(expected)
      expect(bridge.modelCalls.length).toBe(0)
    }
  })

  it.each([
    ['publik not connected', noAiInit()],
    ['Gemini chosen with no key', { ...noAiInit(), llm: 'gemini' }]
  ])('CHAT-12 property (%s): any generated local-topic question without an AI key is answered from D with zero model calls', async (_name, init) => {
    const topicArb = fc.constantFrom(
      { q: 'money summary please', expectRe: /41\.25|99(\.00)?/ },
      { q: 'status of my accounts', expectRe: /AlphaClipsYT|zz_alpha/i },
      { q: 'check Sunset Clips campaign', expectRe: /Sunset Clips/i },
      { q: 'show recent views', expectRe: /12,400|15,400|views/i },
      { q: 'list my clips', expectRe: /Ready Alpha Cut|Top Sunset Moment/i },
      { q: 'what needs attention right now', expectRe: /BetaReelsIG|zz_beta|sign in|login/i }
    )

    await fc.assert(
      fc.asyncProperty(topicArb, async ({ q, expectRe }) => {
        cleanup()
        const { bridge, user } = await openChat({
          init,
          ollama: { running: false, models: [] }
        })
        await sendMessage(user, q)
        expect(bridge.modelCalls.length).toBe(0)
        expect(answerTo(q)).toMatch(expectRe)
      }),
      { seed: CHAT_SEED, numRuns: 6 }
    )
  })
})

describe('CHAT-13 Failures', () => {
  it('CHAT-13 shows a plain line and retry on model error, lost connection, and unusable reply, and keeps the chat usable', async () => {
    let call = 0
    const { bridge, user } = await openChat({
      model: () => {
        call += 1
        if (call === 1) return formatTurnError('network_error', 'Connection lost to AI service.')
        if (call === 2) return null // unusable malformed reply
        return formatTurnOk({ reply: 'Back online and working.', blocks: [{ type: 'money' }] })
      }
    })

    // 1. Model error / lost connection
    await sendMessage(user, 'Check my earnings')
    expect(bodyText()).toMatch(PATTERNS.errorLine)
    const retry1 = findRetryButton()
    expect(retry1).not.toBeNull()

    // 2. Retry hits unusable reply -> still shows plain error line and stays usable
    await user.click(retry1!)
    await settle(60)
    expect(bodyText()).toMatch(PATTERNS.errorLine)

    // 3. Conversation stays usable for the next turn
    await sendMessage(user, 'Try again now')
    expect(bodyText()).toContain('Back online and working.')
    expect(bridge.modelCalls.length).toBeGreaterThanOrEqual(3)
  })

  it('CHAT-13 marks a failed step and stays usable when bot connection fails mid-turn', async () => {
    const { bridge, user } = await openChat({
      model: () => Promise.reject(new Error('Network offline'))
    })

    bridge.setDeskError('Could not reach the posting bot.')
    await sendMessage(user, 'Refresh my status')
    expect(bodyText()).toMatch(PATTERNS.errorLine)

    // Restore connection and confirm chat recovers cleanly
    bridge.setDeskError(null)
    bridge.setModel(() => formatTurnOk({ reply: 'Recovered cleanly.', blocks: [] }))
    await sendMessage(user, 'How about now?')
    expect(bodyText()).toContain('Recovered cleanly.')
  })
})

describe('CHAT-14 Stop', () => {
  it('CHAT-14 Stop button cancels a running turn via chat_setup_cancel, frees composer at once, and drops any late reply', async () => {
    const pending = deferred<unknown>()
    const { bridge, user } = await openChat({
      model: () => pending.promise
    })

    await sendMessage(user, 'Analyze all campaigns')
    const stopBtn = findStopButton()
    expect(stopBtn, 'Stop button must be visible while a turn is running').not.toBeNull()

    await user.click(stopBtn!)
    await flushMicrotasks(30)

    expect(bridge.cancelCalls).toBeGreaterThanOrEqual(1)
    const composer = findComposer()
    expect(composer).not.toBeNull()
    expect(composer!.disabled).toBe(false)

    // Late response arrives after Stop: must NOT appear on screen, must NOT start follow-up calls, must NOT be saved.
    const callsAtStop = bridge.modelCalls.length
    pending.resolve(
      formatTurnOk({
        reply: 'LATE_PHANTOM_ANSWER_DO_NOT_SHOW',
        tool_calls: [{ name: 'money', args: {} }],
        blocks: [{ type: 'money' }]
      })
    )
    await settle(80)

    expect(bridge.modelCalls.length).toBe(callsAtStop)
    expect(bodyText()).not.toContain('LATE_PHANTOM_ANSWER_DO_NOT_SHOW')
    expect(JSON.stringify(bridge.savedPayloads)).not.toContain('LATE_PHANTOM_ANSWER_DO_NOT_SHOW')
  })

  it('CHAT-14 Escape key cancels a running turn just like Stop', async () => {
    const pending = deferred<unknown>()
    const { bridge, user } = await openChat({
      model: () => pending.promise
    })

    await sendMessage(user, 'Long running query')
    fireEvent.keyDown(window, { key: 'Escape' })
    await flushMicrotasks(30)

    expect(bridge.cancelCalls).toBeGreaterThanOrEqual(1)
    expect(findComposer()?.disabled).toBe(false)

    pending.resolve(formatTurnOk({ reply: 'LATE_ESCAPE_REPLY', blocks: [] }))
    await settle(80)
    expect(bodyText()).not.toContain('LATE_ESCAPE_REPLY')
    expect(JSON.stringify(bridge.savedPayloads)).not.toContain('LATE_ESCAPE_REPLY')
  })
})

describe('CHAT-15 Model bounds', () => {
  it('CHAT-15 caps model calls at 3 per turn and drawn blocks at 6 per answer', async () => {
    // 1. Infinite tool loop -> at most 3 model calls in one turn.
    const { bridge, user } = await openChat({
      model: () =>
        formatTurnOk({
          reply: 'Still checking...',
          tool_calls: [{ name: 'overview', args: {} }],
          blocks: []
        })
    })
    await sendMessage(user, 'Loop forever')
    expect(bridge.modelCalls.length).toBeGreaterThanOrEqual(1)
    expect(bridge.modelCalls.length).toBeLessThanOrEqual(3)

    // 2. Oversized block array -> at most 6 blocks drawn for that answer.
    cleanup()
    const twelveBlocks = Array.from({ length: 12 }, (_, i) => ({
      type: 'steps',
      items: [{ label: `Step batch ${i + 1}`, state: 'todo' }]
    }))
    const { user: user2 } = await openChat({
      model: () => formatTurnOk({ reply: 'Twelve blocks.', blocks: twelveBlocks })
    })
    await sendMessage(user2, 'Draw twelve blocks')
    expect(findBlocks('steps').length).toBeLessThanOrEqual(6)
    expect(findBlocks('steps').length).toBeGreaterThanOrEqual(1)
  })

  it('CHAT-15 property: for any excessive tool loop (4..10) and block count (7..16), model calls <= 3 and answer blocks <= 6', async () => {
    const boundArb = fc.record({
      loopLen: fc.integer({ min: 4, max: 10 }),
      blockCount: fc.integer({ min: 7, max: 16 })
    })

    await fc.assert(
      fc.asyncProperty(boundArb, async ({ loopLen, blockCount }) => {
        cleanup()
        let count = 0
        const blocks = Array.from({ length: blockCount }, (_, i) => ({
          type: 'steps',
          items: [{ label: `Item ${i}`, state: 'todo' }]
        }))
        const { bridge, user } = await openChat({
          model: () => {
            count += 1
            if (count <= loopLen) {
              return formatTurnOk({
                reply: `Pass ${count}`,
                tool_calls: [{ name: 'money', args: {} }],
                blocks
              })
            }
            return formatTurnOk({ reply: 'Done.', tool_calls: [], blocks })
          }
        })
        await sendMessage(user, 'Run bounded turn')
        expect(bridge.modelCalls.length).toBeLessThanOrEqual(3)
        expect(findBlocks('steps').length).toBeLessThanOrEqual(6)
      }),
      { seed: CHAT_SEED, numRuns: 6 }
    )
  })
})

describe('CHAT-16 Kept', () => {
  it('CHAT-16 persists messages and blocks across restart, re-draws blocks from current D, re-validates blocks, and keeps succeeded actions done', async () => {
    const { bridge, user } = await openChat({
      model: () =>
        formatTurnOk({
          reply: 'Saved earnings and join button.',
          blocks: [
            { type: 'money' },
            { type: 'action', action: 'join', campaign: 'c_vyro_open' }
          ]
        })
    })

    await sendMessage(user, 'Show money and let me join')
    expect(bodyText()).toMatch(/41\.25/)

    // Tap join so it succeeds before closing the app.
    await user.click(findActionButtons('join')[0])
    await settle(60)
    expect(bridge.writes.length).toBe(1)
    expect(bridge.savedHistory).not.toBeNull()

    // Inject an invalid block into saved history to prove restored blocks are re-validated.
    const stored = structuredClone(bridge.savedHistory) as Record<string, unknown>
    const list = (stored?.messages ?? stored?.turns) as Record<string, unknown>[] | undefined
    if (Array.isArray(list)) {
      const assistantMsg = list.find((m) => Array.isArray(m.blocks))
      if (assistantMsg && Array.isArray(assistantMsg.blocks)) {
        assistantMsg.blocks.push({ type: 'injected_bad_history_block', evil: true })
      }
    }
    bridge.savedHistory = stored

    // Update D before reopening so we verify restored blocks compute from CURRENT D.
    const updatedD = makeRichD()
    updatedD.desk.money!.approved_net_usd = 317.5

    const reopened = await reopenChat(bridge, { data: updatedD })
    expect(bodyText()).toContain('Saved earnings and join button.')
    expect(bodyText()).toMatch(/317\.50/)
    expect(findBlocks('injected_bad_history_block').length).toBe(0)

    // Action button that already succeeded stays done and cannot write again.
    const restoredJoin = findActionButtons('join')[0]
    if (restoredJoin) {
      await reopened.user.click(restoredJoin).catch(() => undefined)
      await flushMicrotasks(20)
    }
    expect(reopened.bridge.writes.length).toBe(0)
  })

  it('CHAT-16 enforces at most 60 saved messages and 500 KB serialized history, and opens empty chat on broken saved files', async () => {
    // 1. Broken saved files all open cleanly to an empty chat overview.
    for (const mode of ['error', 'string', 'null-array', 'bad-shape'] as const) {
      cleanup()
      await openChat({ loadOverride: () => corruptedLoadResponse(mode) })
      expect(findBlocks('overview').length).toBeGreaterThanOrEqual(1)
    }

    // 2. Oversized history saved by the app must stay <= 60 messages and <= 500 KB.
    cleanup()
    const hugeReply = 'R'.repeat(12_000)
    const { bridge, user } = await openChat({
      model: () => formatTurnOk({ reply: hugeReply, blocks: [] })
    })
    for (let i = 0; i < 35; i++) {
      await sendMessage(user, `Turn ${i + 1}`)
    }
    expect(bridge.savedPayloads.length).toBeGreaterThan(0)
    const latest = bridge.savedPayloads[bridge.savedPayloads.length - 1]
    expect(latest.messageCount).toBeLessThanOrEqual(60)
    expect(latest.bytes).toBeLessThanOrEqual(500_000)
  })

  it('CHAT-16 property: any corrupted saved history blob opens cleanly to an empty chat overview without throwing', async () => {
    const corruptArb = fc.oneof(
      fc.string(),
      fc.integer(),
      fc.boolean(),
      fc.array(fc.anything({ maxDepth: 2 })),
      fc.record({ messages: fc.oneof(fc.string(), fc.integer(), fc.array(fc.anything({ maxDepth: 1 }))) })
    )

    await fc.assert(
      fc.asyncProperty(corruptArb, async (blob) => {
        cleanup()
        await openChat({ loadOverride: () => ({ ok: true, session: blob }) })
        expect(findComposer()).not.toBeNull()
        expect(findBlocks('overview').length).toBeGreaterThanOrEqual(1)
      }),
      { seed: CHAT_SEED, numRuns: 6 }
    )
  })
})

describe('CHAT-17 New chat', () => {
  it('CHAT-17 removes history via ai_chat_reset, shows overview, and performs zero other writes', async () => {
    const { bridge, user } = await openChat({
      model: () => formatTurnOk({ reply: 'Unique prior answer XYZ_789.', blocks: [{ type: 'money' }] })
    })

    await sendMessage(user, 'Show prior answer')
    expect(bodyText()).toContain('Unique prior answer XYZ_789.')

    const newBtn = findNewChatButton()
    expect(newBtn, 'Chat screen must have a "New chat" button').not.toBeNull()
    await user.click(newBtn!)
    await settle(60)

    expect(bridge.resetCalls).toBeGreaterThanOrEqual(1)
    expect(bridge.savedHistory).toBeNull()
    expect(bodyText()).not.toContain('Unique prior answer XYZ_789.')
    expect(findBlocks('overview').length).toBeGreaterThanOrEqual(1)
    expect(bridge.writes.length).toBe(0)
  })
})

describe('CHAT-19 Keyboard and size', () => {
  it('CHAT-19 supports keyboard-only flow: Tab reachability, Shift+Enter newline, Enter send, and Space/Enter on choices', async () => {
    let turn = 0
    const { bridge, user } = await openChat({
      model: () => {
        turn += 1
        if (turn === 1) {
          return formatTurnOk({
            reply: 'Pick an option.',
            blocks: [{ type: 'choices', options: [{ label: 'Check earnings', say: 'Show my earnings now' }] }]
          })
        }
        return formatTurnOk({ reply: 'Choice executed cleanly.', blocks: [{ type: 'money' }] })
      }
    })

    // Shift+Enter inserts newline without sending; Enter sends.
    const composer = findComposer()!
    expect(composer.tabIndex).toBeGreaterThanOrEqual(0)
    await user.click(composer)
    await user.keyboard('Line one{Shift>}{Enter}{/Shift}Line two')
    expect(bridge.modelCalls.length).toBe(0)
    expect(composer.value).toContain('Line one')
    expect(composer.value).toContain('Line two')

    await user.keyboard('{Enter}')
    await settle(80)
    expect(bridge.modelCalls.length).toBe(1)

    // Every visible interactive control in Chat must be Tab-reachable (tabIndex >= 0).
    const buttons = screen.getAllByRole('button')
    expect(buttons.length).toBeGreaterThan(0)
    for (const b of buttons) {
      expect(b.tabIndex).toBeGreaterThanOrEqual(0)
    }

    // Activate a choice button using keyboard Space.
    const choiceBlock = findBlocks('choices')[0]
    expect(choiceBlock).toBeTruthy()
    const choiceBtn = choiceBlock.querySelector('button') as HTMLButtonElement | null
    expect(choiceBtn).not.toBeNull()
    choiceBtn!.focus()
    expect(document.activeElement).toBe(choiceBtn)
    await user.keyboard(' ')
    await settle(80)

    expect(bridge.modelCalls.length).toBe(2)
    expect(JSON.stringify(bridge.modelCalls[1].messages)).toContain('Show my earnings now')
    expect(bodyText()).toContain('Choice executed cleanly.')
  })

  it('CHAT-19 stylesheets define focus visibility, responsive non-overflow layout, and theme-aware tokens', () => {
    const aiChatDir = join(process.cwd(), 'src', 'aiChat')
    expect(existsSync(aiChatDir), 'CHAT-19: app/src/aiChat directory must exist').toBe(true)

    const cssFiles = readdirSync(aiChatDir).filter((f) => f.endsWith('.css'))
    const css = cssFiles.map((f) => readFileSync(join(aiChatDir, f), 'utf8')).join('\n')
    const deskCss = readFileSync(join(process.cwd(), 'src', 'desk', 'desk.css'), 'utf8')
    const combined = `${css}\n${deskCss}`

    expect(combined).toMatch(/:focus-visible|:focus/)
    // Uses shared CSS theme variables or prefers-color-scheme so light/dark follows system theme.
    expect(combined).toMatch(/var\(--|prefers-color-scheme/)
    // No fixed min-width larger than 900px in aiChat CSS.
    const minWidths = [...css.matchAll(/min-width\s*:\s*(\d+)px/gi)].map((m) => Number(m[1]))
    for (const px of minWidths) {
      expect(px).toBeLessThanOrEqual(900)
    }
  })
})

describe('CHAT-20 Set-up untouched', () => {
  it('CHAT-20 set-up chat keeps its own history, prompt command, and CH1-CH13 behaviour independent of AI chat', async () => {
    const setupSession = {
      version: 1,
      engine: 'publik',
      messages: [
        { id: 'm1', role: 'assistant', text: 'SETUP_ONLY_GREETING_42', ts: Date.now() }
      ],
      steps: [],
      done: false
    }

    const { bridge, user } = await openChat({
      setupInitialHistory: setupSession,
      model: () => formatTurnOk({ reply: 'AI_CHAT_ONLY_REPLY_99', blocks: [] })
    })

    // Use AI chat and reset it with New chat.
    await sendMessage(user, 'Hello AI chat')
    expect(bodyText()).toContain('AI_CHAT_ONLY_REPLY_99')
    const newBtn = findNewChatButton()
    expect(newBtn).not.toBeNull()
    await user.click(newBtn!)
    await settle(60)

    // Set-up chat's saved history must remain completely untouched.
    expect(bridge.setupSavedHistory).toEqual(setupSession)

    // Open the set-up chat from Settings (CH1).
    await user.click(tab('Home')!)
    await settle(60)
    await user.click(screen.getByRole('button', { name: 'Settings' }))
    await settle(60)
    const setupBtn = screen.queryAllByRole('button').find((b) => /set up by chat/i.test((b.textContent ?? '').trim()))
    expect(setupBtn, 'Settings must expose "Set up by chat" (CH1/CHAT-20)').toBeTruthy()
    await user.click(setupBtn!)
    await settle(80)

    // Set-up chat must load its own separate greeting, have 0 password inputs (CH5), and use chat_setup_turn.
    expect(bodyText()).toContain('SETUP_ONLY_GREETING_42')
    expect(document.querySelectorAll('input[type="password"]').length).toBe(0)

    const setupBox = findComposer()
    expect(setupBox).not.toBeNull()
    const aiCallsBefore = bridge.modelCalls.length
    await user.click(setupBox!)
    await user.paste('Check my setup status')
    await user.keyboard('{Enter}')
    await settle(80)

    expect(bridge.setupModelCalls.length).toBeGreaterThanOrEqual(1)
    expect(bridge.modelCalls.length).toBe(aiCallsBefore)
  })

  it('CHAT-20 / CH1 a Home with accounts still offers "Set up by chat"', async () => {
    const { user } = await openChat()
    await user.click(tab('Home')!)
    await settle(60)
    const setupBtn = screen.queryAllByRole('button').find((b) => /set up by chat/i.test((b.textContent ?? '').trim()))
    expect(setupBtn, 'CH1: "Set up by chat" is reachable from Home, empty and populated').toBeTruthy()
  })
})
