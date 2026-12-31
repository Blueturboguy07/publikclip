// @vitest-environment jsdom
/**
 * Specification-derived tests for CHAT-1, CHAT-2, CHAT-3, CHAT-4, and CHAT-6 (docs/INVARIANTS.md).
 * Fixed fast-check seed: 20261229.
 */
import { cleanup, fireEvent } from '@testing-library/react'
import * as fc from 'fast-check'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  LISTED_TOOLS,
  PATTERNS,
  findBlocks,
  findChatNavButton,
  findComposer,
  formatTurnOk,
  spacedText
} from './ai-chat-adapter'
import { CHAT_SEED, bodyText, goScreen, makeRichD, mountApp, openChat, sendMessage } from './ai-chat-kit'
import { settle, tab } from './au/kit'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const TOP_BAR_SCREENS = ['Home', 'Clips', 'Appeals', 'Campaigns', 'Research', 'Studio'] as const

describe('CHAT-1 Reach', () => {
  it('CHAT-1 opens Chat in one tap from every top-bar screen and returns to every screen from Chat top bar', async () => {
    const { user } = await mountApp()

    for (const screenName of TOP_BAR_SCREENS) {
      await goScreen(user, screenName)
      const chatBtn = findChatNavButton()
      expect(chatBtn, `Top bar on ${screenName} must include a "Chat" button`).not.toBeNull()
      await user.click(chatBtn!)
      await settle(60)
      expect(findComposer(), `Clicking Chat from ${screenName} must open AiChat`).not.toBeNull()

      // Chat's own top bar must lead back to every screen.
      for (const target of TOP_BAR_SCREENS) {
        expect(tab(target), `Chat top bar must have a button for ${target}`).toBeTruthy()
      }
      await goScreen(user, screenName)
    }
  })

  it('CHAT-1 Ctrl+J and Cmd+J open Chat from any screen with a top bar', async () => {
    const { user } = await mountApp()

    await goScreen(user, 'Campaigns')
    fireEvent.keyDown(window, { key: 'j', ctrlKey: true })
    await settle(60)
    expect(findComposer()).not.toBeNull()

    await goScreen(user, 'Clips')
    fireEvent.keyDown(window, { key: 'j', metaKey: true })
    await settle(60)
    expect(findComposer()).not.toBeNull()
  })

  it('CHAT-1 property: from any top-bar screen, opening Chat via click, Ctrl+J, or Cmd+J reaches Chat and navigates back to any target screen', async () => {
    const navArb = fc.record({
      start: fc.constantFrom(...TOP_BAR_SCREENS),
      method: fc.constantFrom('click' as const, 'ctrl' as const, 'meta' as const),
      dest: fc.constantFrom(...TOP_BAR_SCREENS)
    })

    await fc.assert(
      fc.asyncProperty(navArb, async ({ start, method, dest }) => {
        cleanup()
        const { user } = await mountApp()
        await goScreen(user, start)
        if (method === 'click') {
          const btn = findChatNavButton()
          expect(btn).not.toBeNull()
          await user.click(btn!)
        } else if (method === 'ctrl') {
          fireEvent.keyDown(window, { key: 'j', ctrlKey: true })
        } else {
          fireEvent.keyDown(window, { key: 'j', metaKey: true })
        }
        await settle(60)
        expect(findComposer()).not.toBeNull()

        const destTab = tab(dest)
        expect(destTab).toBeTruthy()
        await user.click(destTab!)
        await settle(60)
        expect(tab(dest)?.getAttribute('aria-current')).toBeTruthy()
      }),
      { seed: CHAT_SEED, numRuns: 8 }
    )
  })
})

describe('CHAT-2 Overview', () => {
  it('CHAT-2 empty chat draws the overview of D with zero model calls and zero write calls', async () => {
    const { bridge } = await openChat()

    expect(bridge.modelCalls.length).toBe(0)
    expect(bridge.writes.length).toBe(0)

    const blocks = findBlocks('overview')
    expect(blocks.length).toBeGreaterThanOrEqual(1)

    const txt = bodyText()
    // What posted, what is earning, what needs the owner, and account health from D.
    expect(txt).toMatch(/41\.25|99(\.00)?/)
    expect(txt).toMatch(/AlphaClipsYT|zz_alpha/i)
    expect(txt).toMatch(/BetaReelsIG|zz_beta/i)
    expect(txt).toMatch(/sign in|login|needs|attention|reconnect/i)
  })

  it('CHAT-2 property: for any valid D, opening an empty chat shows the overview from D with 0 model calls and 0 writes', async () => {
    const dArb = fc.record({
      approvedUsd: fc.integer({ min: 11, max: 950 }),
      handle: fc.stringMatching(/^acct[a-z]{4,7}$/),
      needsSignIn: fc.boolean()
    })

    await fc.assert(
      fc.asyncProperty(dArb, async ({ approvedUsd, handle, needsSignIn }) => {
        cleanup()
        const d = makeRichD()
        d.desk.money = {
          approved_net_usd: approvedUsd,
          approved_posts: 1,
          approved_posts_read: 1,
          pending_net_usd: 12,
          pending_posts: 1,
          pending_posts_read: 1
        }
        d.accounts[0].handle = handle
        d.desk.accounts![0].handle = handle
        d.desk.needs_you = needsSignIn
          ? [{ account: 'zz_beta', platform: 'instagram', code: 'login_required' }]
          : []

        const { bridge } = await openChat({ data: d })
        expect(bridge.modelCalls.length).toBe(0)
        expect(bridge.writes.length).toBe(0)
        expect(findBlocks('overview').length).toBeGreaterThanOrEqual(1)
        const txt = bodyText()
        expect(txt).toContain(String(approvedUsd))
        expect(txt).toContain(handle)
      }),
      { seed: CHAT_SEED, numRuns: 6 }
    )
  })
})

describe('CHAT-3 Numbers from data', () => {
  it('CHAT-3 ignores model-supplied numeric fields, dates, and images inside blocks and draws values strictly from D', async () => {
    const { user } = await openChat({
      model: () =>
        formatTurnOk({
          reply: 'Here are your numbers.',
          blocks: [
            {
              type: 'money',
              paid_usd: 999999,
              approved_net_usd: 777777,
              pending_net_usd: 666666
            },
            {
              type: 'campaign',
              campaign: 'c_vyro_open',
              cpm: 888,
              budget_remaining: 555555,
              ends_at: '1999-01-01',
              thumb_url: 'https://evil.example/fake.png'
            },
            {
              type: 'views',
              account: 'zz_alpha',
              days: 7,
              views: 4444444
            }
          ]
        })
    })

    await sendMessage(user, 'Show my money, Sunset Clips, and views')

    const moneyBlocks = findBlocks('money')
    const campaignBlocks = findBlocks('campaign')
    const viewsBlocks = findBlocks('views')
    expect(moneyBlocks.length).toBeGreaterThanOrEqual(1)
    expect(campaignBlocks.length).toBeGreaterThanOrEqual(1)
    expect(viewsBlocks.length).toBeGreaterThanOrEqual(1)

    const allBlockText = [...moneyBlocks, ...campaignBlocks, ...viewsBlocks]
      .map((el) => el.textContent ?? '')
      .join(' ')

    // Model-fabricated figures must never appear in drawn blocks.
    expect(allBlockText).not.toContain('999,999')
    expect(allBlockText).not.toContain('999999')
    expect(allBlockText).not.toContain('777,777')
    expect(allBlockText).not.toContain('777777')
    expect(allBlockText).not.toContain('555,555')
    expect(allBlockText).not.toContain('555555')
    expect(allBlockText).not.toContain('4,444,444')
    expect(allBlockText).not.toContain('4444444')
    expect(allBlockText).not.toContain('1999')

    // Real values from D must appear.
    expect(moneyBlocks[0].textContent ?? '').toMatch(/41\.25|99(\.00)?/)
    expect(campaignBlocks[0].textContent ?? '').toMatch(/4\.50|3,800/)

    // Model-supplied image URL must never be rendered.
    for (const img of document.querySelectorAll('img')) {
      expect(img.getAttribute('src') ?? '').not.toContain('evil.example')
    }
  })

  it('CHAT-3 property: arbitrary fabricated numbers sent by the model inside a money or campaign block never appear on screen', async () => {
    const fakeNumArb = fc.record({
      fakePaid: fc.integer({ min: 200001, max: 987654 }),
      fakeBudget: fc.integer({ min: 200001, max: 987654 })
    })

    await fc.assert(
      fc.asyncProperty(fakeNumArb, async ({ fakePaid, fakeBudget }) => {
        cleanup()
        const { user } = await openChat({
          model: () =>
            formatTurnOk({
              reply: 'Checked.',
              blocks: [
                { type: 'money', paid_usd: fakePaid, approved_net_usd: fakePaid },
                { type: 'campaign', campaign: 'c_vyro_open', budget_remaining: fakeBudget, cpm: fakeBudget }
              ]
            })
        })
        await sendMessage(user, 'Show numbers')

        const blockText = [...findBlocks('money'), ...findBlocks('campaign')]
          .map((b) => b.textContent ?? '')
          .join(' ')
        expect(blockText).not.toContain(String(fakePaid))
        expect(blockText).not.toContain(fakePaid.toLocaleString('en-US'))
        expect(blockText).not.toContain(String(fakeBudget))
        expect(blockText).not.toContain(fakeBudget.toLocaleString('en-US'))
        expect(blockText).toMatch(/41\.25/)
      }),
      { seed: CHAT_SEED, numRuns: 6 }
    )
  })
})

describe('CHAT-4 Missing is missing', () => {
  it('CHAT-4 renders absent values in D as Unknown or omitted with explanation (never 0) and missing references as not found', async () => {
    const d = makeRichD()
    d.desk.money = { approved_net_usd: null, pending_net_usd: null, approved_posts: null, pending_posts: null }
    d.desk.earnings = { paid_usd: null, est_usd: null, views: null, posts: 1, tracked: 0 }
    d.desk.campaigns![0].budget_total = null
    d.desk.campaigns![0].budget_spent = null
    d.desk.campaigns![0].ends_at = null
    d.desk.campaigns![0].score = undefined
    d.desk.campaigns![0].profit = undefined
    d.marketplaceCampaigns[0].budget_total = null
    d.marketplaceCampaigns[0].budget_remaining = null
    d.marketplaceCampaigns[0].ends_at = null

    const { user } = await openChat({
      data: d,
      model: () =>
        formatTurnOk({
          reply: 'Here is what exists.',
          blocks: [
            { type: 'money' },
            { type: 'campaign', campaign: 'nonexistent-campaign-999' },
            { type: 'health', account: 'ghost-account-999' }
          ]
        })
    })

    await sendMessage(user, 'Check missing data')

    const moneyEl = findBlocks('money')[0]
    expect(moneyEl).toBeTruthy()
    const moneyTxt = spacedText(moneyEl)
    expect(moneyTxt).toMatch(PATTERNS.unknown)
    expect(moneyTxt).not.toMatch(/\$0(\.00)?\b/)

    const campEl = findBlocks('campaign')[0]
    const healthEl = findBlocks('health')[0]
    expect((campEl?.textContent ?? bodyText())).toMatch(PATTERNS.notFound)
    expect((healthEl?.textContent ?? bodyText())).toMatch(PATTERNS.notFound)
  })

  it('CHAT-4 property: any nonexistent campaign or account reference produces a plain not-found line without throwing or faking 0', async () => {
    const ghostIdArb = fc.stringMatching(/^ghost_[a-z0-9]{5,12}$/)

    await fc.assert(
      fc.asyncProperty(ghostIdArb, async (ghostId) => {
        cleanup()
        const { user } = await openChat({
          model: () =>
            formatTurnOk({
              reply: 'Looked it up.',
              blocks: [{ type: 'campaign', campaign: ghostId }]
            })
        })
        await sendMessage(user, `Find ${ghostId}`)
        expect(bodyText()).toMatch(PATTERNS.notFound)
      }),
      { seed: CHAT_SEED, numRuns: 6 }
    )
  })
})

describe('CHAT-6 Tools only read', () => {
  it('CHAT-6 all 7 listed tools perform zero writes/posts/spends and unknown tool names return an error result to the model', async () => {
    let step = 0
    const { bridge, user } = await openChat({
      model: (args) => {
        step += 1
        if (step === 1) {
          return formatTurnOk({
            reply: '',
            tool_calls: [
              { name: 'overview', args: {} },
              { name: 'money', args: {} },
              { name: 'accounts', args: {} },
              { name: 'campaigns', args: { filter: 'all' } },
              { name: 'campaign', args: { query: 'Sunset Clips' } },
              { name: 'clips', args: { state: 'ready' } },
              { name: 'views', args: { days: 7 } },
              { name: 'delete_everything', args: { force: true } }
            ],
            blocks: []
          })
        }
        // Second call must receive tool results including an error for the unknown tool.
        const historyDump = JSON.stringify(args.messages)
        expect(historyDump).toMatch(/delete_everything/i)
        expect(historyDump).toMatch(/unknown|error|not allowed|invalid|unsupported/i)
        return formatTurnOk({
          reply: 'All read tools finished safely.',
          tool_calls: [],
          blocks: [{ type: 'money' }]
        })
      }
    })

    await sendMessage(user, 'Run full check')

    expect(bridge.modelCalls.length).toBeGreaterThanOrEqual(2)
    expect(bridge.writes.length).toBe(0)
    expect(bodyText()).toContain('All read tools finished safely.')
  })

  it('CHAT-6 the 7 listed tools and an unknown one, four per model call, only read', async () => {
    const calls = [
      [
        { name: 'overview', args: {} },
        { name: 'money', args: {} },
        { name: 'accounts', args: {} },
        { name: 'campaigns', args: { filter: 'all' } }
      ],
      [
        { name: 'campaign', args: { query: 'Sunset Clips' } },
        { name: 'clips', args: { state: 'ready' } },
        { name: 'views', args: { days: 7 } },
        { name: 'delete_everything', args: { force: true } }
      ]
    ]
    let step = 0
    let last = ''
    const { bridge, user } = await openChat({
      model: (args) => {
        const tool_calls = calls[step++]
        if (tool_calls) return formatTurnOk({ reply: '', tool_calls, blocks: [] })
        last = args.messages.map((m) => m.content).join('\n')
        return formatTurnOk({ reply: 'All read tools finished safely.', blocks: [{ type: 'money' }] })
      }
    })
    await sendMessage(user, 'Run full check')

    for (const name of [...LISTED_TOOLS, 'delete_everything']) expect(last).toContain(`tool:${name}`)
    expect(last).toMatch(/delete_everything[\s\S]{0,200}?(no such tool|unknown|not allowed|unsupported)/i)
    expect(last).toContain('Ready Alpha Cut')
    expect(bridge.writes.length).toBe(0)
    expect(bodyText()).toContain('All read tools finished safely.')
  })

  it('CHAT-6 property: arbitrary unknown or write-like tool names never trigger a write and always feed an error back to the model', async () => {
    const hostileToolArb = fc.oneof(
      fc.constantFrom('post_now', 'clip_queue', 'campaign_set', 'delete_job', 'shell_exec', 'bot_start'),
      fc.stringMatching(/^bad_tool_[a-z0-9]{3,8}$/)
    )

    await fc.assert(
      fc.asyncProperty(hostileToolArb, async (toolName) => {
        cleanup()
        let sawError = false
        let call = 0
        const { bridge, user } = await openChat({
          model: (args) => {
            call += 1
            if (call === 1) {
              return formatTurnOk({
                reply: '',
                tool_calls: [{ name: toolName, args: { campaign: 'c_vyro_open', clip: 'clip_ready_1' } }],
                blocks: []
              })
            }
            sawError = /error|unknown|unsupported|invalid|not allowed/i.test(JSON.stringify(args.messages))
            return formatTurnOk({ reply: 'Handled error.', tool_calls: [], blocks: [] })
          }
        })

        expect((LISTED_TOOLS as readonly string[]).includes(toolName)).toBe(false)
        await sendMessage(user, 'Do something')
        expect(bridge.writes.length).toBe(0)
        expect(sawError).toBe(true)
      }),
      { seed: CHAT_SEED, numRuns: 6 }
    )
  })
})
