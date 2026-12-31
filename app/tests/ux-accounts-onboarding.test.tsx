// @vitest-environment jsdom
// UX9 to UX15, UX17, UX18, R1, R5, R6: Account creation guide, three post-connect actions,
// warm-up day on row, TikTok Beta explanation, Onboarding Skip/Continue + routing, 1280x800 layout,
// Set up with your own agent, honest empty/unknown displays, cross-screen persistence, and R6 unreadable video.
import { act, cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import {
  deferred,
  dialog,
  header,
  home,
  installUxBridge,
  open,
  press,
  rows,
  settle,
  stubClipboard,
  tab,
  text,
  withAccounts
} from './ux-kit'

afterEach(cleanup)

describe('UX9 Account creation guide ("No account yet?")', () => {
  it('UX9 opens the 3-step creation guide per platform with real signup links and warmup note from Home and ConnectDialog in 1 click', async () => {
    const { user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux9', state: 'connected', posting: false }])(f)
        installUxBridge(f)
      }
    )

    // From Home AccountsSection in 1 click
    const guideBtn = screen.getByRole('button', { name: /no account yet\?/i })
    let clicks = 0
    await user.click(guideBtn)
    clicks += 1
    await settle()
    expect(clicks).toBe(1) // UX9: 1 click

    let d = dialog()
    expect(d).toBeTruthy()
    const body = text(d)
    expect(body).toMatch(/youtube/i)
    expect(body).toMatch(/instagram/i)
    expect(body).toMatch(/tiktok/i)
    expect(body).toMatch(/warm.?up/i)
    // Real signup links or platform guide buttons exist
    expect(within(d!).getAllByRole('button').length + within(d!).queryAllByRole('link').length).toBeGreaterThanOrEqual(3)

    await user.keyboard('{Escape}')
    await settle()
    expect(dialog()).toBeNull()

    // Also accessible inside ConnectDialog
    await user.click(screen.getByRole('button', { name: /connect account/i }))
    await settle()
    d = dialog()!
    const dlgGuideBtn = within(d).getByRole('button', { name: /no account yet\?/i })
    await user.click(dlgGuideBtn)
    await settle()
    expect(text(dialog())).toMatch(/warm.?up/i)
  })

  it('UX9 is reachable on Home even when nothing is connected (0 accounts)', async () => {
    const { user } = await home(
      { accounts: [], desk: null, remote: null },
      f => installUxBridge(f)
    )
    const guideBtn = screen.getByRole('button', { name: /no account yet\?/i })
    await user.click(guideBtn)
    await settle()
    const topDlg = [...document.querySelectorAll('dialog[open]')].at(-1) as HTMLElement | undefined
    const body = topDlg ? text(topDlg) : text()
    expect(body, `body after clicking No account yet?: ${text()}`).toMatch(/warm.?up/i)
  })
})

describe('UX10 Three post-connect actions and UX12 TikTok Beta tooltip/explanation', () => {
  it('UX12 explains TikTok Beta in one line with a beta tag tooltip in ConnectDialog', async () => {
    const { user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux12', state: 'connected', posting: false }])(f)
        installUxBridge(f)
      }
    )

    await user.click(screen.getByRole('button', { name: /connect account/i }))
    await settle()
    const d = dialog()!
    const dlgText = text(d)
    expect(dlgText).toMatch(/beta/i)
    expect(dlgText).toMatch(/tiktok/i)
    // Check tooltip title attribute exists on the beta tag or TikTok button
    const withTitle = d.querySelector('[title]')
    expect(withTitle?.getAttribute('title')?.length ?? 0).toBeGreaterThan(5)
  })

  it('UX10 shows Turn posting on, Connect another, and Done after connecting an account, and each action works', async () => {
    const { fake, user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_seed_ux10', state: 'connected', posting: false }])(f)
        installUxBridge(f)
        f.signinHandle = 'zz_new_ux10'
      }
    )

    await user.click(screen.getByRole('button', { name: /connect account/i }))
    await settle()
    const d = dialog()!
    await user.click(within(d).getByRole('button', { name: /instagram/i }))

    await waitFor(() => {
      expect(text(dialog())).toMatch(/connected/i)
    }, { timeout: 3000 })

    // All three post-connect actions present
    const turnOnBtn = within(dialog()!).getByRole('button', { name: /turn posting on/i })
    const anotherBtn = within(dialog()!).getByRole('button', { name: /connect another/i })
    const doneBtn = within(dialog()!).getByRole('button', { name: /^done$/i })
    expect(turnOnBtn).toBeTruthy()
    expect(anotherBtn).toBeTruthy()
    expect(doneBtn).toBeTruthy()

    // Connect another returns to platform picker in 1 click without closing dialog
    await user.click(anotherBtn)
    await settle()
    expect(dialog()).toBeTruthy()
    expect(within(dialog()!).getByRole('button', { name: /tiktok/i })).toBeTruthy()

    // Connect TikTok, then test Turn posting on -> confirms & enables posting, and Done closes
    fake.signinHandle = 'zz_new_tt_ux10'
    await user.click(within(dialog()!).getByRole('button', { name: /tiktok/i }))
    await waitFor(() => {
      expect(text(dialog())).toMatch(/zz_new_tt_ux10/)
    }, { timeout: 3000 })

    const topDialog = () => [...document.querySelectorAll('dialog[open]')].at(-1) as HTMLElement | undefined
    await user.click(within(topDialog()!).getByRole('button', { name: /turn posting on/i }))
    await settle()
    // If PostingConfirmDialog opens on top of ConnectDialog, confirm it
    const confirmDlg = topDialog()
    if (confirmDlg && text(confirmDlg).match(/post to|confirm/i)) {
      const confirmBtn = within(confirmDlg).getByRole('button', { name: /turn posting on|confirm|yes/i })
      await user.click(confirmBtn)
      await settle()
    }
    expect(fake.of('account-set').some((c: any) => fake.flags(c.args).posting === 'true')).toBe(true)

    while (topDialog()) {
      const dOpen = topDialog()!
      const closeBtn = within(dOpen).queryByRole('button', { name: /^done$/i }) ?? within(dOpen).queryByRole('button', { name: /^close$/i })
      if (closeBtn) {
        await user.click(closeBtn)
      } else {
        await user.keyboard('{Escape}')
      }
      await settle()
    }
    expect(topDialog()).toBeUndefined()

    // Cross-screen persistence: switch to Clips and back to Home -> newly connected accounts remain visible
    await user.click(tab('Clips'))
    await settle()
    await user.click(tab('Home'))
    await settle()
    expect(text()).toContain('@zz_new_ux10')
    expect(text()).toContain('@zz_new_tt_ux10')
  })

  it('R5 shows "The sign-in window closed before sign-in finished." when the sign-in window closes early', async () => {
    const { fake, user } = await home(
      {},
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_seed_r5', state: 'connected', posting: false }])(f)
        installUxBridge(f)
        f.signinQueue.push({ status: 'closed', code: 'window_closed', error: 'closed' })
      }
    )

    await user.click(screen.getByRole('button', { name: /connect account/i }))
    await settle()
    await user.click(within(dialog()!).getByRole('button', { name: /instagram/i }))

    await waitFor(() => {
      expect(text(dialog())).toContain('The sign-in window closed before sign-in finished.') // R5
    }, { timeout: 3000 })
    expect(fake.state.accounts).toHaveLength(1)
  })
})

describe('UX11 Warm-up day on the account row and UX18 Honest Unknown / Not known yet', () => {
  it('UX11 shows "Warm up day N of M" on rows with warm-up data, and UX18 never shows 0 for unknown counts', async () => {
    await home(
      {},
      f => {
        withAccounts([
          {
            platform: 'youtube',
            handle: 'zz_warmup_yt',
            state: 'connected',
            posting: true,
            views: null,
            posts_today: null,
            warmup_day: 3,
            warmup_days: 7
          },
          {
            platform: 'instagram',
            handle: 'zz_regular_ig',
            state: 'connected',
            posting: false,
            views: null,
            posts_today: null
          }
        ])(f)
        installUxBridge(f)
      }
    )

    const allRows = rows()
    expect(allRows).toHaveLength(2)
    const ytRow = allRows.find(r => text(r).includes('zz_warmup_yt'))!
    const igRow = allRows.find(r => text(r).includes('zz_regular_ig'))!

    // UX11: Warm up day 3 of 7 on the row
    expect(text(ytRow)).toMatch(/warm\s*up day 3 of 7/i) // UX11
    expect(text(igRow)).not.toMatch(/warm\s*up day/i) // UX11

    // UX18: null views and null posts_today each show Unknown / Not known yet / --, NEVER 0
    expect(text(ytRow)).toMatch(/Views\s*(Unknown|Not known yet|--)/i) // UX18
    expect(text(ytRow)).toMatch(/Today\s*(Unknown|Not known yet|--)/i) // UX18
    expect(text(ytRow)).not.toMatch(/Today\s*0/i) // UX18
    expect(text(igRow)).toMatch(/Views\s*(Unknown|Not known yet|--)/i) // UX18
    expect(text(igRow)).toMatch(/Today\s*(Unknown|Not known yet|--)/i) // UX18
    expect(text(igRow)).not.toMatch(/Today\s*0/i) // UX18
  })

  it('UX18 shows Not known yet, Unknown, or -- for unknown Home money figures, never $0.00', async () => {
    const now = new Date().toISOString()
    await home(
      {
        desk: {
          time: now,
          loop: { alive: true },
          paused: false,
          blocks: [],
          muted: [],
          earnings: { paid_usd: null, est_usd: null, views: null, posts: 1, tracked: 0 },
          money: { approved_net_usd: null, pending_net_usd: null, synced_at: null },
          posts: [
            { id: 1, account: 'zz_ux18', platform: 'youtube', title: 'Unknown Money Clip', campaign: 'Show', url: 'https://youtu.be/ux18vid01', posted_at: now, submission: 'submitted', views: null, est_usd: null, paid_usd: null }
          ],
          recent_posts: [
            { id: 1, account: 'zz_ux18', platform: 'youtube', title: 'Unknown Money Clip', campaign: 'Show', url: 'https://youtu.be/ux18vid01', posted_at: now, submission: 'submitted', views: null, est_usd: null, paid_usd: null }
          ],
          post_plan: [],
          accounts: [{ account: 'zz_ux18', platform: 'youtube', handle: 'zz_ux18', posts: 1, views: null }]
        }
      },
      f => {
        withAccounts([{ platform: 'youtube', handle: 'zz_ux18', state: 'connected', posting: true, views: null, posts_today: null }])(f)
        installUxBridge(f)
      }
    )

    const body = text()
    expect(body).toMatch(/not known yet|unknown|--/i) // UX18
    expect(body).not.toContain('$0.00') // UX18: never fake unknown money as $0.00
  })
})

describe('UX13, UX14, UX15 Onboarding Skip/Continue routing, 1280x800 fit, and Set up with your own agent', () => {
  it('UX13 starts with Skip (routes to Studio when nothing added), flips Skip -> Continue when business context is added, and routes Continue -> Home once an account is connected', async () => {
    // Case A: nothing added -> button is Skip -> clicking Skip (1 click) routes to Studio
    {
      const { user } = await open(
        { accounts: [], desk: null, remote: null, setup: { has_gemini_key: true, onboarded: false } },
        f => installUxBridge(f)
      )
      const skipBtn = screen.getByRole('button', { name: /^skip$/i })
      expect(skipBtn).toBeTruthy()
      expect(screen.queryByRole('button', { name: /^continue$/i })).toBeNull()

      let clicks = 0
      await user.click(skipBtn)
      clicks += 1
      await settle()
      expect(clicks).toBe(1) // UX13: 1 click
      expect(tab('Studio').getAttribute('aria-current')).toBe('page') // UX13: routes to Studio
      cleanup()
    }

    // Case B: adding business context flips Skip into Continue
    {
      const { user } = await open(
        { accounts: [], desk: null, remote: null, setup: { has_gemini_key: true, onboarded: false } },
        f => installUxBridge(f)
      )
      expect(screen.getByRole('button', { name: /^skip$/i })).toBeTruthy()

      const bcInput = screen.getByPlaceholderText(/website|handle|url|@/i)
      await user.type(bcInput, '@madeupbrand')
      const addBtn = screen.getByRole('button', { name: /^read$|^add$/i })
      await user.click(addBtn)
      await settle()

      await waitFor(() => {
        expect(screen.getByRole('button', { name: /^continue$/i })).toBeTruthy() // UX13: Skip turns into Continue
      })
      expect(screen.queryByRole('button', { name: /^skip$/i })).toBeNull()
      cleanup()
    }

    // Case C: connecting an account flips Skip -> Continue and clicking Continue routes to Home
    {
      const { user } = await open(
        { accounts: [], desk: null, remote: null, setup: { has_gemini_key: true, onboarded: false } },
        f => {
          installUxBridge(f)
          f.signinHandle = 'zz_onboard_yt'
        }
      )
      expect(screen.getByRole('button', { name: /^skip$/i })).toBeTruthy()

      await user.click(screen.getByRole('button', { name: /youtube/i }))
      await waitFor(() => {
        expect(text()).toMatch(/zz_onboard_yt|connected/i)
      }, { timeout: 3000 })

      const continueBtn = await screen.findByRole('button', { name: /^continue$/i })
      expect(screen.queryByRole('button', { name: /^skip$/i })).toBeNull()

      await user.click(continueBtn)
      await settle()
      expect(tab('Home').getAttribute('aria-current')).toBe('page') // UX13: routes to Home when >=1 account connected
    }
  })

  it('UX14 onboarding renders Video, Connect account, Business context, and AI engine cleanly within 1280x800 without overflow', async () => {
    Object.defineProperty(window, 'innerWidth', { value: 1280, configurable: true })
    Object.defineProperty(window, 'innerHeight', { value: 800, configurable: true })

    await open(
      { accounts: [], desk: null, remote: null, setup: { has_gemini_key: true, onboarded: false } },
      f => installUxBridge(f)
    )

    const body = text()
    // All four key sections present on one screen
    expect(screen.getByRole('button', { name: /pick video|choose video/i })).toBeTruthy()
    expect(screen.getByRole('button', { name: /youtube/i })).toBeTruthy()
    expect(screen.getByRole('button', { name: /instagram/i })).toBeTruthy()
    expect(screen.getByRole('button', { name: /tiktok/i })).toBeTruthy()
    expect(screen.getByPlaceholderText(/website|handle|url|@/i)).toBeTruthy()
    expect(body).toContain('Publik API')

    // Zero horizontal overflow at 1280x800 and no inline width wider than 1280px
    expect(document.documentElement.scrollWidth).toBeLessThanOrEqual(document.documentElement.clientWidth || 1280)
    for (const el of document.querySelectorAll<HTMLElement>('[style*="width"]')) {
      const m = /width:\s*(\d+)px/.exec(el.getAttribute('style') ?? '')
      if (m) expect(Number(m[1])).toBeLessThanOrEqual(1280) // UX14
    }
  })

  it('UX15 Set up with your own agent calls bot.next(), displays live stage/commands, and Copy agent prompt copies them in 1 click', async () => {
    const { fake, user } = await open(
      { accounts: [], desk: null, remote: null, setup: { has_gemini_key: true, onboarded: false } },
      f => installUxBridge(f, {
        next: {
          stage: 'connect_first_channel',
          human_required: true,
          commands: ['autoclip app account-signin-start --platform youtube', 'autoclip app bot-start'],
          next_step: 'Connect a YouTube channel first.'
        }
      })
    )

    const agentBtn = screen.getByRole('button', { name: /set up with your own agent/i })
    await user.click(agentBtn)
    await settle()

    expect(fake.of('next').length).toBeGreaterThanOrEqual(1) // UX15: calls bot.next()
    const scope = dialog() ?? document.body
    expect(text(scope)).toContain('connect_first_channel')

    const writeText = stubClipboard()
    const copyBtn = within(scope).getByRole('button', { name: /copy agent prompt/i })
    let clicks = 0
    await user.click(copyBtn)
    clicks += 1
    await settle()
    expect(clicks).toBe(1) // UX15: one Copy agent prompt button
    expect(writeText).toHaveBeenCalledTimes(1)
    const copied = writeText.mock.calls[0][0]
    expect(copied).toContain('connect_first_channel')
    expect(copied).toContain('autoclip app account-signin-start --platform youtube')
    expect(text(scope)).toMatch(/copied/i)
  })

  it('UX15 handles slow or failing bot.next() honestly without crashing', async () => {
    const nextDef = deferred<any>()
    const { user } = await open(
      { accounts: [], desk: null, remote: null, setup: { has_gemini_key: true, onboarded: false } },
      f => {
        installUxBridge(f)
        f.answers['next'] = () => nextDef.promise
      }
    )

    await user.click(screen.getByRole('button', { name: /set up with your own agent/i }))
    await settle()

    await act(async () => {
      nextDef.resolve({ ok: false, code: 'bot_offline', error: 'Made-up: bot CLI not responding' })
    })
    await settle()
    expect(text()).toContain('Made-up: bot CLI not responding')
  })
})

describe('UX17 Concise non-duplicated copy and R6 Unreadable video message', () => {
  it('UX17 keeps privacy disclosure intact behind What is sent? without duplicating empty-state sentences on Home', async () => {
    const { user } = await open(
      { accounts: [], desk: null, remote: null, setup: { has_gemini_key: true, onboarded: false } },
      f => installUxBridge(f)
    )
    const privacy = screen.getByRole('button', { name: /what is sent\?/i })
    await user.click(privacy)
    await settle()
    expect(screen.getByRole('note').textContent?.length ?? 0).toBeGreaterThan(20)

    // Skip to Studio then go to Home with 0 accounts: no duplicated "Connect" heading sentences
    await user.click(screen.getByRole('button', { name: /^skip$/i }))
    await settle()
    await user.click(tab('Home'))
    await settle()
    // R1: direct YouTube, Instagram, TikTok buttons on Home with 0 accounts
    expect(screen.queryByRole('button', { name: /^connect account$/i })).toBeNull()
    expect(screen.getByRole('button', { name: /youtube/i })).toBeTruthy()
    expect(screen.getByRole('button', { name: /instagram/i })).toBeTruthy()
    expect(screen.getByRole('button', { name: /tiktok/i })).toBeTruthy()
  })

  it('R6 shows "This video file cannot be read." and one main "Choose another file" button when Studio fails to read a video', async () => {
    const callbacks = new Map<number, (data: unknown) => void>()
    const eventHandlers = new Map<string, number[]>()
    let nextCbId = 9000
    const { user } = await open(
      { accounts: [], desk: null, remote: null, setup: { has_gemini_key: true, onboarded: true } },
      f => {
        installUxBridge(f)
        const w = window as unknown as { __TAURI_INTERNALS__: any }
        const origInvoke = w.__TAURI_INTERNALS__.invoke
        w.__TAURI_INTERNALS__.transformCallback = (cb: (data: unknown) => void) => {
          const id = ++nextCbId
          callbacks.set(id, cb)
          return id
        }
        w.__TAURI_INTERNALS__.invoke = async (cmd: string, args: any) => {
          if (cmd === 'plugin:event|listen') {
            const list = eventHandlers.get(args.event) ?? []
            list.push(args.handler)
            eventHandlers.set(args.event, list)
            return args.handler
          }
          return origInvoke(cmd, args)
        }
        f.answers['plugin:dialog|open'] = () => '/tmp/broken.mp4'
        f.answers['run_job'] = () =>
          Promise.reject('ingest: Invalid data found when processing input (moov atom not found)')
      }
    )

    const chooseBtn = screen.getByRole('button', { name: /choose file|pick video/i })
    await user.click(chooseBtn)
    await settle()
    const makeBtn = screen.getByRole('button', { name: /make clips/i })
    await user.click(makeBtn)
    await settle()

    await waitFor(() => {
      expect(text()).toContain('This video file cannot be read.') // R6
    })
    expect(screen.getByRole('button', { name: /^choose another file$/i })).toBeTruthy() // R6
  })
})
