// @vitest-environment jsdom
// Independent UI and real-bot tests for UX610, UX611, UX614, UX615 (owner-pasted campaigns).
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import Campaigns from '../src/components/Campaigns'
import { useDesk } from '../src/desk/useDesk'
import { useMarket } from '../src/desk/useMarket'
import { askBot, createTempBotHomes, type TempBotHomes } from './wire/desktop-bridge'
import { installJsdomPolyfills } from './wire/ui-kit'

installJsdomPolyfills()

interface BridgeCall {
  cmd: string
  verb?: string
  args?: string[]
  raw?: Record<string, unknown>
}

interface BotBridge {
  homes: TempBotHomes
  calls: BridgeCall[]
  openedUrls: string[]
  setBotHook: (hook: ((verb: string, args: string[]) => Promise<Record<string, unknown> | null> | Record<string, unknown> | null) | null) => void
  cleanup: () => void
}

function expandCampaignAddArgs(args: string[]): string[] {
  const out: string[] = []
  for (let i = 0; i < args.length; i += 2) {
    const flag = args[i]
    const value = args[i + 1] ?? ''
    if (flag === '--footage') {
      const urls = JSON.parse(value) as string[]
      for (const u of urls) out.push('--footage', u)
    } else if (flag === '--rule-document') {
      const docs = JSON.parse(value) as [string, string][]
      for (const [u, text] of docs) out.push('--rule-document', u, ` ${text}`)
    } else {
      out.push(`${flag}=${value}`)
    }
  }
  return out
}

function encodeBotArgs(args: string[]): string[] {
  const out: string[] = []
  for (let i = 0; i < args.length; i += 1) {
    const token = args[i]
    if (token.startsWith('--') && i + 1 < args.length && !args[i + 1].startsWith('--')) {
      const val = args[i + 1]
      out.push(val.startsWith('-') ? `${token}=${val}` : token)
      if (!val.startsWith('-')) out.push(val)
      i += 1
    } else {
      out.push(token)
    }
  }
  return out
}

function installPasteBotBridge(): BotBridge {
  const homes = createTempBotHomes('pc-ux610-')
  const calls: BridgeCall[] = []
  const openedUrls: string[] = []
  let botHook: ((verb: string, args: string[]) => Promise<Record<string, unknown> | null> | Record<string, unknown> | null) | null = null

  const w = window as unknown as Record<string, unknown>
  w.isTauri = true
  w.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener: () => {} }
  w.__TAURI_INTERNALS__ = {
    metadata: { currentWindow: { label: 'main' }, currentWebview: { label: 'main', windowLabel: 'main' } },
    async invoke(cmd: string, rawArgs?: Record<string, unknown>) {
      const raw = rawArgs ?? {}
      if (cmd === 'plugin:event|listen') return 1
      if (cmd === 'plugin:event|unlisten') return null
      if (cmd === 'plugin:opener|open_url') {
        openedUrls.push(String(raw.url ?? ''))
        calls.push({ cmd, raw })
        return null
      }
      if (cmd === 'bot_app') {
        const verb = String(raw.verb ?? '')
        const args = Array.isArray(raw.args) ? raw.args.map(String) : []
        calls.push({ cmd, verb, args, raw })
        if (botHook) {
          const overridden = await botHook(verb, args)
          if (overridden !== null) return overridden
        }
        const cliArgs = verb === 'campaign-add' ? expandCampaignAddArgs(args) : encodeBotArgs(args)
        const res = await askBot(homes, verb, cliArgs)
        return res.json
      }
      calls.push({ cmd, raw })
      if (cmd === 'desk_read') {
        const st = await askBot(homes, 'status', [])
        const desk = st.json.ok ? (st.json.desk as Record<string, unknown> | null) : null
        const camps = Array.isArray(desk?.campaigns) ? desk.campaigns : []
        if (desk && camps.length > 0) {
          return { ok: true, source: 'local', status: desk, mtime: Date.now() }
        }
        return { ok: false, error: 'no_accounts', message: 'Connect an account first.' }
      }
      if (cmd === 'research_availability') return { available: false, reason: null, home: homes.autoclipHome }
      if (cmd === 'research_status') return { ok: true, last_run: null, cooldowns: [], suggestions: [] }
      if (cmd === 'marketplace_connections') return { ok: true, connections: [] }
      if (cmd === 'marketplace_campaigns') return { ok: true, campaigns: [] }
      return null
    },
    transformCallback() {
      return 1
    },
    convertFileSrc(p: string) {
      return p
    }
  }

  return {
    homes,
    calls,
    openedUrls,
    setBotHook(hook) {
      botHook = hook
    },
    cleanup() {
      delete w.__TAURI_INTERNALS__
      delete w.__TAURI_EVENT_PLUGIN_INTERNALS__
      delete w.isTauri
      homes.cleanup()
    }
  }
}

function CampaignsHost() {
  const feed = useDesk()
  const market = useMarket()
  return (
    <Campaigns
      feed={feed}
      market={market}
      go={() => {}}
      find={null}
      openPlatformsSignal={0}
      onClipCampaign={async () => ({ ok: false, error: "unused" })}
    />
  )
}

function flagValue(args: string[], flag: string): string | undefined {
  const idx = args.indexOf(flag)
  return idx >= 0 ? args[idx + 1] : undefined
}

let bridge: BotBridge | null = null

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
  bridge = installPasteBotBridge()
})

afterEach(() => {
  cleanup()
  bridge?.cleanup()
  bridge = null
})

describe('UX610 to UX611, UX614, UX615: Paste a campaign on Campaigns screen', () => {
  it('UX610: Campaigns renders exactly one Add a campaign action with zero connected accounts, recognizes only valid Promote.fun and Try Shoot HTTPS campaign URLs, and makes zero marketplace requests or mutations while opening and typing', async () => {
    const user = userEvent.setup()
    render(<CampaignsHost />)

    await waitFor(() => {
      expect(screen.getAllByRole('button', { name: 'Add a campaign' })).toHaveLength(1)
    })

    const beforeCount = bridge!.calls.length
    await user.click(screen.getByRole('button', { name: 'Add a campaign' }))

    const dialog = await screen.findByRole('dialog', { name: 'Add a campaign' })
    const linkInput = within(dialog).getByLabelText(/Campaign link/i)
    const textInput = within(dialog).getByLabelText('Campaign text')

    const validCases: Array<[string, string]> = [
      ['https://promote.fun/campaigns/summer-launch', 'Promote.fun'],
      ['https://www.promote.fun/c/creator-1?ref=home#rules', 'Promote.fun'],
      ['HTTPS://WWW.PROMOTE.FUN/campaigns/upper', 'Promote.fun'],
      ['https://tryshoot.com/campaigns/shoot-alpha', 'Try Shoot'],
      ['https://www.tryshoot.com/brief/42?tab=payout', 'Try Shoot']
    ]
    for (const [url, expected] of validCases) {
      fireEvent.change(linkInput, { target: { value: url } })
      expect(within(dialog).getByText(new RegExp(expected))).toBeTruthy()
    }

    const invalidLinks = [
      'http://promote.fun/campaigns/http-only',
      'https://promote.fun/',
      'https://promote.fun///',
      'https://promote.fun/?ref=1',
      'https://user:pass@promote.fun/campaigns/creds',
      'https://user' + '@' + 'tryshoot.com/campaigns/creds',
      'https://promote.fun:443/campaigns/port',
      'https://tryshoot.com:8443/campaigns/port',
      'https://app.promote.fun/campaigns/sub',
      'https://promote.fun.evil.com/campaigns/spoof',
      'https://clipster.gg/campaigns/other'
    ]
    for (const bad of invalidLinks) {
      fireEvent.change(linkInput, { target: { value: bad } })
      expect(within(dialog).queryByText(/· Promote\.fun|· Try Shoot/)).toBeNull()
    }

    fireEvent.change(textInput, {
      target: {
        value: 'Title: Typing Only\nPlatforms: YouTube, TikTok\nCPM: $3.00\nMinimum views: 10,000'
      }
    })

    const afterCalls = bridge!.calls.slice(beforeCount)
    expect(afterCalls.filter((c) => c.cmd.startsWith('marketplace_'))).toHaveLength(0)
    expect(afterCalls.filter((c) => c.verb && ['campaign-add', 'campaign-joined', 'campaign-end', 'campaign-set'].includes(c.verb))).toHaveLength(0)
  })

  it('UX611 UX614: paste link and text, correct a field, save to real bundled bot closes sheet and displays local campaign with zero accounts', async () => {
    const user = userEvent.setup()
    render(<CampaignsHost />)

    await user.click(await screen.findByRole('button', { name: 'Add a campaign' }))
    const dialog = await screen.findByRole('dialog', { name: 'Add a campaign' })

    fireEvent.change(within(dialog).getByLabelText(/Campaign link/i), {
      target: { value: 'https://promote.fun/campaigns/podcast-alpha' }
    })
    fireEvent.change(within(dialog).getByLabelText('Campaign text'), {
      target: {
        value: [
          'Title: Podcast Alpha Clips',
          'Platforms: YouTube Shorts, TikTok',
          'CPM: $2.00',
          'Minimum views: 5,000',
          'Cap per post: $300',
          'Budget left: $12,000',
          'End date: 2027-06-30',
          '',
          'Clip funny stories from our weekly podcast interviews with clear captions and zero spam.'
        ].join('\n')
      }
    })

    const cpmInput = within(dialog).getByLabelText('Pay per 1,000 views ($)') as HTMLInputElement
    expect(cpmInput.value).toBe('2')
    await user.clear(cpmInput)
    await user.type(cpmInput, '3.25')

    await user.click(within(dialog).getByRole('button', { name: 'Save campaign' }))

    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Add a campaign' })).toBeNull()
    }, { timeout: 15_000 })

    const addCalls = bridge!.calls.filter((c) => c.verb === 'campaign-add')
    expect(addCalls).toHaveLength(1)
    const sent = addCalls[0].args ?? []
    expect(flagValue(sent, '--source')).toBe('promotefun')
    expect(flagValue(sent, '--url')).toBe('https://promote.fun/campaigns/podcast-alpha')
    expect(flagValue(sent, '--title')).toBe('Podcast Alpha Clips')
    expect(flagValue(sent, '--platforms')).toBe('youtube,tiktok')
    expect(flagValue(sent, '--cpm')).toBe('3.25')
    expect(flagValue(sent, '--min-views')).toBe('5000')
    expect(flagValue(sent, '--cap-per-post')).toBe('300')
    expect(flagValue(sent, '--budget-left')).toBe('12000')
    expect(flagValue(sent, '--end-date')).toBe('2027-06-30')
    expect(flagValue(sent, '--footage')).toBeUndefined()
    expect(flagValue(sent, '--rule-document')).toBeUndefined()

    await waitFor(() => {
      expect(screen.getAllByText('Podcast Alpha Clips').length).toBeGreaterThan(0)
    }, { timeout: 15_000 })
  })

  it('UX611 UX614: titled campaign with recognized link and supported platform can be saved with unknown pay terms, omitting empty optional terms and showing exact held reason', async () => {
    const user = userEvent.setup()
    render(<CampaignsHost />)

    await user.click(await screen.findByRole('button', { name: 'Add a campaign' }))
    const dialog = await screen.findByRole('dialog', { name: 'Add a campaign' })

    fireEvent.change(within(dialog).getByLabelText(/Campaign link/i), {
      target: { value: 'https://www.tryshoot.com/campaigns/no-pay-terms' }
    })
    fireEvent.change(within(dialog).getByLabelText('Campaign text'), {
      target: { value: 'Cut highlights from our behind the scenes episodes with clean subtitles.' }
    })
    fireEvent.change(within(dialog).getByLabelText('Title'), {
      target: { value: 'Unknown Pay Brief' }
    })
    await user.click(within(dialog).getByLabelText('YouTube'))
    await user.click(within(dialog).getByRole('button', { name: 'Save campaign' }))

    const statusMsg = await within(dialog).findByRole('status', {}, { timeout: 15_000 })
    expect(statusMsg.textContent).toBe('Enter the pay per 1,000 views.')
    expect(screen.getByRole('dialog', { name: 'Add a campaign' })).toBeTruthy()

    const addCalls = bridge!.calls.filter((c) => c.verb === 'campaign-add')
    expect(addCalls).toHaveLength(1)
    const sent = addCalls[0].args ?? []
    expect(flagValue(sent, '--source')).toBe('tryshoot')
    expect(flagValue(sent, '--cpm')).toBeUndefined()
    expect(flagValue(sent, '--min-views')).toBeUndefined()
    expect(flagValue(sent, '--cap-per-post')).toBeUndefined()
    expect(flagValue(sent, '--budget-left')).toBeUndefined()
    expect(flagValue(sent, '--end-date')).toBeUndefined()
    expect(flagValue(sent, '--footage')).toBeUndefined()
    expect(flagValue(sent, '--rule-document')).toBeUndefined()
  })

  it('UX611 UX614: held for linked rule documents shows one field per URL, retains prior documents for unchanged brief and link, and closes once real bot accepts', async () => {
    const user = userEvent.setup()
    render(<CampaignsHost />)

    await user.click(await screen.findByRole('button', { name: 'Add a campaign' }))
    const dialog = await screen.findByRole('dialog', { name: 'Add a campaign' })

    const doc1 = 'https://docs.google.com/document/d/first-rules-doc'
    const doc2 = 'https://notion.so/second-rules-doc'
    const doc1Text = 'Complete creator guidelines document one: use clean clips from interviews, keep pacing tight, add readable captions, avoid misleading thumbnails, follow platform community standards, and include accurate attribution.'
    const doc2Text = 'Additional submission checklist document two: upload vertical nine by sixteen clips between twenty and fifty seconds, keep audio balanced, never use copyrighted background tracks, and hand in the public post link.'

    fireEvent.change(within(dialog).getByLabelText(/Campaign link/i), {
      target: { value: 'https://tryshoot.com/campaigns/two-docs' }
    })
    fireEvent.change(within(dialog).getByLabelText('Campaign text'), {
      target: {
        value: [
          'Title: Two Linked Docs Campaign',
          'Platforms: YouTube',
          'CPM: $4.00',
          `Read primary guidelines at ${doc1} and checklist at ${doc2} before clipping.`
        ].join('\n')
      }
    })

    await user.click(within(dialog).getByRole('button', { name: 'Save campaign' }))
    await waitFor(() => {
      expect(within(dialog).getByRole('status').textContent).toBe(`rules link not read: ${doc1}`)
    }, { timeout: 15_000 })

    const docLinks1 = within(dialog).getAllByRole('link')
    expect(docLinks1).toHaveLength(1)
    expect(docLinks1[0].textContent).toBe(doc1)

    fireEvent.change(within(dialog).getByLabelText(/Paste the rules from this link/i), {
      target: { value: doc1Text }
    })

    await user.click(within(dialog).getByRole('button', { name: 'Save campaign' }))
    await waitFor(() => {
      expect(within(dialog).getByRole('status').textContent).toBe(`rules link not read: ${doc2}`)
    }, { timeout: 15_000 })

    const docLinks2 = within(dialog).getAllByRole('link')
    expect(docLinks2).toHaveLength(1)
    expect(docLinks2[0].textContent).toBe(doc2)

    fireEvent.change(within(dialog).getByLabelText(/Paste the rules from this link/i), {
      target: { value: doc2Text }
    })

    await user.click(within(dialog).getByRole('button', { name: 'Save campaign' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Add a campaign' })).toBeNull()
    }, { timeout: 15_000 })

    const addCalls = bridge!.calls.filter((c) => c.verb === 'campaign-add')
    expect(addCalls).toHaveLength(3)
    const thirdDocs = JSON.parse(flagValue(addCalls[2].args ?? [], '--rule-document') ?? '[]') as [string, string][]
    expect(thirdDocs).toEqual([
      [doc1, doc1Text],
      [doc2, doc2Text]
    ])
  })

  it('UX611: held with non-web URL after rules link not read does not render a linked-document field, and refused by real bot keeps sheet open with exact error', async () => {
    const user = userEvent.setup()
    render(<CampaignsHost />)

    await user.click(await screen.findByRole('button', { name: 'Add a campaign' }))
    const dialog = await screen.findByRole('dialog', { name: 'Add a campaign' })

    fireEvent.change(within(dialog).getByLabelText(/Campaign link/i), {
      target: { value: 'https://promote.fun/campaigns/bad-doc-link' }
    })
    fireEvent.change(within(dialog).getByLabelText('Title'), {
      target: { value: 'Non Web Doc Link' }
    })
    await user.click(within(dialog).getByLabelText('YouTube'))

    bridge!.setBotHook((verb) => {
      if (verb !== 'campaign-add') return null
      return { ok: true, id: 'promotefun-x', status: 'held', reason: 'rules link not read: javascript:alert(1)', updated: false }
    })
    await user.click(within(dialog).getByRole('button', { name: 'Save campaign' }))
    await waitFor(() => {
      expect(within(dialog).getByRole('status').textContent).toBe('rules link not read: javascript:alert(1)')
    })
    expect(within(dialog).queryByLabelText(/Paste the rules from this link/i)).toBeNull()

    bridge!.setBotHook(null)
    fireEvent.change(within(dialog).getByLabelText('Campaign text'), {
      target: {
        value: 'Title: Casino Slots Promo\nPlatforms: YouTube\nCPM: $5\nPromote online casino slots and sports betting promos with bonus codes.'
      }
    })
    await user.click(within(dialog).getByRole('button', { name: 'Save campaign' }))

    const alert = await within(dialog).findByRole('alert', {}, { timeout: 15_000 })
    expect(alert.textContent).toMatch(/Campaign refused/i)
    expect(screen.getByRole('dialog', { name: 'Add a campaign' })).toBeTruthy()
  })

  it('UX611: saving twice fast while pending sends exactly one campaign-add request', async () => {
    const user = userEvent.setup()
    render(<CampaignsHost />)

    await user.click(await screen.findByRole('button', { name: 'Add a campaign' }))
    const dialog = await screen.findByRole('dialog', { name: 'Add a campaign' })

    fireEvent.change(within(dialog).getByLabelText(/Campaign link/i), {
      target: { value: 'https://promote.fun/campaigns/double-save' }
    })
    fireEvent.change(within(dialog).getByLabelText('Campaign text'), {
      target: {
        value: 'Title: Fast Click Campaign\nPlatforms: YouTube\nCPM: $2.50\nClip clean moments from our live show with subtitles and clear hooks.'
      }
    })

    let release: (() => void) | null = null
    bridge!.setBotHook((verb, args) => {
      if (verb !== 'campaign-add') return null
      return new Promise((resolve) => {
        release = () => {
          void askBot(bridge!.homes, 'campaign-add', expandCampaignAddArgs(args)).then((real) => resolve(real.json))
        }
      })
    })

    const saveBtn = within(dialog).getByRole('button', { name: 'Save campaign' })
    const form = dialog.querySelector('form')!
    fireEvent.click(saveBtn)
    fireEvent.click(saveBtn)
    fireEvent.submit(form)

    await waitFor(() => {
      expect(bridge!.calls.filter((c) => c.verb === 'campaign-add')).toHaveLength(1)
    })
    expect((within(dialog).getByRole('button', { name: 'Saving...' }) as HTMLButtonElement).disabled).toBe(true)

    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.getByRole('dialog', { name: 'Add a campaign' })).toBeTruthy()
    expect(bridge!.calls.filter((c) => c.verb === 'campaign-add')).toHaveLength(1)

    release!()
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Add a campaign' })).toBeNull()
    }, { timeout: 15_000 })
    expect(bridge!.calls.filter((c) => c.verb === 'campaign-add')).toHaveLength(1)
  })

  it('UX610 UX611 UX615: closes with Escape, completes full paste-and-save flow via keyboard only, and CSS wraps cleanly using theme variables', async () => {
    const user = userEvent.setup()
    render(<CampaignsHost />)

    const addBtn = await screen.findByRole('button', { name: 'Add a campaign' })
    addBtn.focus()
    await user.keyboard('{Enter}')

    expect(await screen.findByRole('dialog', { name: 'Add a campaign' })).toBeTruthy()
    await user.keyboard('{Escape}')
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Add a campaign' })).toBeNull()
    })
    expect(bridge!.calls.filter((c) => c.verb === 'campaign-add')).toHaveLength(0)

    addBtn.focus()
    await user.keyboard('{Enter}')
    const dialog = await screen.findByRole('dialog', { name: 'Add a campaign' })

    const linkInput = within(dialog).getByLabelText(/Campaign link/i)
    linkInput.focus()
    await user.keyboard('https://tryshoot.com/campaigns/keyboard-flow')

    const textInput = within(dialog).getByLabelText('Campaign text')
    textInput.focus()
    fireEvent.change(textInput, {
      target: { value: 'Share clear clips from our founder Q&A sessions with subtitles.' }
    })

    const titleInput = within(dialog).getByLabelText('Title')
    titleInput.focus()
    await user.keyboard('Keyboard Flow Campaign')

    const ytCheckbox = within(dialog).getByLabelText('YouTube') as HTMLInputElement
    ytCheckbox.focus()
    await user.keyboard(' ')
    expect(ytCheckbox.checked).toBe(true)

    const cpmInput = within(dialog).getByLabelText('Pay per 1,000 views ($)')
    cpmInput.focus()
    await user.keyboard('4')

    const saveBtn = within(dialog).getByRole('button', { name: 'Save campaign' })
    saveBtn.focus()
    await user.keyboard('{Enter}')

    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Add a campaign' })).toBeNull()
    }, { timeout: 15_000 })
    expect(bridge!.calls.filter((c) => c.verb === 'campaign-add')).toHaveLength(1)

    const uxCss = readFileSync(resolve(__dirname, '../src/desk/ux-b.css'), 'utf8')
    expect(uxCss).toMatch(/\.ux-pasted-form a,\s*\.ux-pasted-form p\s*\{\s*overflow-wrap:\s*anywhere/)
    expect(uxCss).toMatch(/\.ux-pasted-platforms\s*\{[^}]*flex-wrap:\s*wrap/)
    expect(uxCss).toMatch(/\.ux-pasted-fields input:not\(\[type="checkbox"\]\),\s*\.ux-pasted-fields textarea\s*\{[^}]*background:\s*var\(--panel\)[^}]*color:\s*var\(--text\)/)
  })
})
