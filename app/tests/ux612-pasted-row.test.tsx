// @vitest-environment jsdom
// Independent UI and real-bot tests for UX612, UX614, UX615 (pasted campaign row actions).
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

interface RowBotBridge {
  homes: TempBotHomes
  calls: BridgeCall[]
  openedUrls: string[]
  setBotHook: (hook: ((verb: string, args: string[]) => Promise<Record<string, unknown> | null> | Record<string, unknown> | null) | null) => void
  setDeskGate: (gate: (() => Promise<void>) | null) => void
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

function installRowBotBridge(): RowBotBridge {
  const homes = createTempBotHomes('pc-ux612-')
  const calls: BridgeCall[] = []
  const openedUrls: string[] = []
  let botHook: ((verb: string, args: string[]) => Promise<Record<string, unknown> | null> | Record<string, unknown> | null) | null = null
  let deskGate: (() => Promise<void>) | null = null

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
        const cliArgs = verb === 'campaign-add' ? expandCampaignAddArgs(args) : args
        const res = await askBot(homes, verb, cliArgs)
        return res.json
      }
      calls.push({ cmd, raw })
      if (cmd === 'desk_read') {
        // Capture current status before pausing so an in-flight read delivers the stale snapshot
        const st = await askBot(homes, 'status', [])
        if (deskGate) {
          const gate = deskGate
          deskGate = null
          await gate()
        }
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
    setDeskGate(gate) {
      deskGate = gate
    },
    cleanup() {
      delete w.__TAURI_INTERNALS__
      delete w.__TAURI_EVENT_PLUGIN_INTERNALS__
      delete w.isTauri
      homes.cleanup()
    }
  }
}

function CampaignsHost({ onFeed }: { onFeed?: (feed: { read: () => void; reading: boolean }) => void } = {}) {
  const feed = useDesk()
  const market = useMarket()
  onFeed?.({ read: feed.read, reading: feed.reading })
  return (
    <Campaigns
      feed={feed}
      market={market}
      go={() => {}}
      find={null}
      openPlatformsSignal={0}
      onClipCampaign={async () => ({ ok: false, error: 'unused' })}
    />
  )
}

async function seedPastedCampaign(
  homes: TempBotHomes,
  opts: {
    source?: 'promotefun' | 'tryshoot'
    url: string
    title: string
    cpm?: string
    rules?: string
  }
): Promise<{ id: string; key: string }> {
  const args = [
    `--source=${opts.source ?? 'promotefun'}`,
    `--url=${opts.url}`,
    `--title=${opts.title}`,
    '--platforms=youtube,tiktok',
    `--rules=${opts.rules ?? 'Clip highlights from our creator podcast episodes with clean captions and honest framing.'}`
  ]
  if (opts.cpm !== undefined) args.push(`--cpm=${opts.cpm}`)
  const add = await askBot(homes, 'campaign-add', args)
  expect(add.json.ok).toBe(true)
  const st = await askBot(homes, 'status', [])
  const camps = ((st.json.desk as Record<string, unknown>)?.campaigns ?? []) as Array<Record<string, unknown>>
  const row = camps.find((c) => c.title === opts.title)
  if (!row) throw new Error(`Seeded campaign not found: ${opts.title}`)
  return { id: String(row.id), key: String(row.key) }
}

let bridge: RowBotBridge | null = null

beforeEach(() => {
  localStorage.clear()
  sessionStorage.clear()
  bridge = installRowBotBridge()
})

afterEach(() => {
  cleanup()
  bridge?.cleanup()
  bridge = null
})

describe('UX612, UX614, UX615: Pasted campaign row actions', () => {
  it('UX612: pasted row with closed=false stays visible with zero social accounts, opens URL with zero mutations, and I joined calls campaign-joined once then hides I joined', async () => {
    const user = userEvent.setup()
    const url = 'https://promote.fun/campaigns/row-open-test'
    const seeded = await seedPastedCampaign(bridge!.homes, {
      source: 'promotefun',
      url,
      title: 'Row Open Test',
      cpm: '3.00'
    })

    render(<CampaignsHost />)

    const actionsGroup = await screen.findByRole('group', { name: 'Actions for Row Open Test' }, { timeout: 15_000 })
    const openBtn = within(actionsGroup).getByRole('button', { name: 'Open campaign' })
    const joinBtn = within(actionsGroup).getByRole('button', { name: 'I joined' })
    const endBtn = within(actionsGroup).getByRole('button', { name: 'End' })
    expect(openBtn).toBeTruthy()
    expect(joinBtn).toBeTruthy()
    expect(endBtn).toBeTruthy()

    const beforeOpenMutations = bridge!.calls.filter((c) => c.verb && ['campaign-joined', 'campaign-end', 'campaign-add'].includes(c.verb)).length
    await user.click(openBtn)
    expect(bridge!.openedUrls).toEqual([url])
    expect(bridge!.calls.filter((c) => c.verb && ['campaign-joined', 'campaign-end', 'campaign-add'].includes(c.verb))).toHaveLength(beforeOpenMutations)

    await user.click(joinBtn)
    await waitFor(() => {
      expect(screen.getByText(/Marked joined: Row Open Test\./)).toBeTruthy()
      const group = screen.getByRole('group', { name: 'Actions for Row Open Test' })
      expect(within(group).queryByRole('button', { name: 'Saving...' })).toBeNull()
      expect(within(group).queryByRole('button', { name: 'I joined' })).toBeNull()
    }, { timeout: 15_000 })

    const joinCalls = bridge!.calls.filter((c) => c.verb === 'campaign-joined')
    expect(joinCalls).toHaveLength(1)
    expect(joinCalls[0].args).toEqual(['--id', seeded.key])

    const updatedGroup = screen.getByRole('group', { name: 'Actions for Row Open Test' })
    expect(within(updatedGroup).getByRole('button', { name: 'Open campaign' })).toBeTruthy()
    expect(within(updatedGroup).getByRole('button', { name: 'End' })).toBeTruthy()
  })

  it('UX612: joining a held pasted row shows the real bot refusal and keeps I joined visible', async () => {
    const user = userEvent.setup()
    await seedPastedCampaign(bridge!.homes, {
      source: 'tryshoot',
      url: 'https://tryshoot.com/campaigns/held-no-cpm',
      title: 'Held Missing Pay'
    })

    render(<CampaignsHost />)

    const actionsGroup = await screen.findByRole('group', { name: 'Actions for Held Missing Pay' }, { timeout: 15_000 })
    await user.click(within(actionsGroup).getByRole('button', { name: 'I joined' }))

    const alert = await screen.findByRole('alert', {}, { timeout: 15_000 })
    expect(alert.textContent).toBe('Enter the pay per 1,000 views.')
    expect(within(screen.getByRole('group', { name: 'Actions for Held Missing Pay' })).getByRole('button', { name: 'I joined' })).toBeTruthy()
  })

  it('UX612 UX614 UX615: End confirmation discloses permanence, cancel by Cancel button, Escape, and backdrop makes zero campaign-end calls, and confirm sends bot ID once then hides row actions', async () => {
    const user = userEvent.setup()
    const seeded = await seedPastedCampaign(bridge!.homes, {
      source: 'promotefun',
      url: 'https://promote.fun/campaigns/end-me',
      title: 'End Me Campaign',
      cpm: '2.50'
    })

    render(<CampaignsHost />)

    const getEndBtn = async () => {
      const group = await screen.findByRole('group', { name: 'Actions for End Me Campaign' }, { timeout: 15_000 })
      return within(group).getByRole('button', { name: 'End' })
    }

    // Route 1: Cancel button
    await user.click(await getEndBtn())
    let dialog = await screen.findByRole('dialog', { name: 'End campaign?' })
    expect(dialog.textContent).toMatch(/permanent/i)
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'End campaign?' })).toBeNull()
    })
    expect(bridge!.calls.filter((c) => c.verb === 'campaign-end')).toHaveLength(0)

    // Route 2: Escape key
    await user.click(await getEndBtn())
    await screen.findByRole('dialog', { name: 'End campaign?' })
    await user.keyboard('{Escape}')
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'End campaign?' })).toBeNull()
    })
    expect(bridge!.calls.filter((c) => c.verb === 'campaign-end')).toHaveLength(0)

    // Route 3: Backdrop click on dialog element itself
    await user.click(await getEndBtn())
    dialog = await screen.findByRole('dialog', { name: 'End campaign?' })
    fireEvent.click(dialog)
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'End campaign?' })).toBeNull()
    })
    expect(bridge!.calls.filter((c) => c.verb === 'campaign-end')).toHaveLength(0)

    // Refusal shown if bot refuses campaign-end
    bridge!.setBotHook((verb) => {
      if (verb !== 'campaign-end') return null
      return { ok: false, code: 'bad_state', error: 'Cannot end right now.' }
    })
    await user.click(await getEndBtn())
    dialog = await screen.findByRole('dialog', { name: 'End campaign?' })
    await user.click(within(dialog).getByRole('button', { name: 'End campaign' }))
    expect((await within(dialog).findByRole('alert')).textContent).toBe('Cannot end right now.')
    expect(screen.getByRole('dialog', { name: 'End campaign?' })).toBeTruthy()

    // Confirm against real bot via keyboard
    bridge!.setBotHook(null)
    const confirmBtn = within(dialog).getByRole('button', { name: 'End campaign' })
    confirmBtn.focus()
    await user.keyboard('{Enter}')

    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'End campaign?' })).toBeNull()
    }, { timeout: 15_000 })

    const endCalls = bridge!.calls.filter((c) => c.verb === 'campaign-end')
    expect(endCalls).toHaveLength(2)
    expect(endCalls[1].args).toEqual(['--id', seeded.id])

    await waitFor(() => {
      expect(screen.queryByRole('group', { name: 'Actions for End Me Campaign' })).toBeNull()
    }, { timeout: 15_000 })
  })

  it('UX612: successful add and end each request a fresh desk read even when a desk read is already running', async () => {
    const user = userEvent.setup()
    await seedPastedCampaign(bridge!.homes, {
      source: 'promotefun',
      url: 'https://promote.fun/campaigns/refresh-end',
      title: 'Refresh On End',
      cpm: '2.00'
    })

    let feedHandle = { read: () => {}, reading: true }
    render(<CampaignsHost onFeed={(f) => { feedHandle = f }} />)
    await screen.findByRole('group', { name: 'Actions for Refresh On End' }, { timeout: 15_000 })
    await waitFor(() => expect(feedHandle.reading).toBe(false))

    // 1. Add while a desk read is in flight
    let releaseRead1!: () => void
    let enteredGate1!: () => void
    const atGate1 = new Promise<void>((res) => { enteredGate1 = res })
    bridge!.setDeskGate(() => {
      enteredGate1()
      return new Promise<void>((res) => { releaseRead1 = res })
    })
    const readsBeforeAdd = bridge!.calls.filter((c) => c.cmd === 'desk_read').length
    feedHandle.read()
    await atGate1

    await user.click(screen.getByRole('button', { name: 'Add a campaign' }))
    const addDlg = await screen.findByRole('dialog', { name: 'Add a campaign' })
    fireEvent.change(within(addDlg).getByLabelText(/Campaign link/i), {
      target: { value: 'https://tryshoot.com/campaigns/added-during-read' }
    })
    fireEvent.change(within(addDlg).getByLabelText('Campaign text'), {
      target: { value: 'Title: Added During Read\nPlatforms: YouTube\nCPM: $3\nClip clean segments from our livestream interviews with captions.' }
    })
    await user.click(within(addDlg).getByRole('button', { name: 'Save campaign' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'Add a campaign' })).toBeNull()
    }, { timeout: 15_000 })

    releaseRead1()
    await waitFor(() => {
      expect(bridge!.calls.filter((c) => c.cmd === 'desk_read').length).toBeGreaterThanOrEqual(readsBeforeAdd + 2)
      expect(screen.getAllByText('Added During Read').length).toBeGreaterThan(0)
      expect(feedHandle.reading).toBe(false)
    }, { timeout: 15_000 })

    // 2. End while a desk read is in flight
    let releaseRead2!: () => void
    let enteredGate2!: () => void
    const atGate2 = new Promise<void>((res) => { enteredGate2 = res })
    bridge!.setDeskGate(() => {
      enteredGate2()
      return new Promise<void>((res) => { releaseRead2 = res })
    })
    const readsBeforeEnd = bridge!.calls.filter((c) => c.cmd === 'desk_read').length
    feedHandle.read()
    await atGate2

    const group = screen.getByRole('group', { name: 'Actions for Refresh On End' })
    await user.click(within(group).getByRole('button', { name: 'End' }))
    const endDlg = await screen.findByRole('dialog', { name: 'End campaign?' })
    await user.click(within(endDlg).getByRole('button', { name: 'End campaign' }))
    await waitFor(() => {
      expect(screen.queryByRole('dialog', { name: 'End campaign?' })).toBeNull()
    }, { timeout: 15_000 })

    releaseRead2()
    await waitFor(() => {
      expect(bridge!.calls.filter((c) => c.cmd === 'desk_read').length).toBeGreaterThanOrEqual(readsBeforeEnd + 2)
      expect(screen.queryByRole('group', { name: 'Actions for Refresh On End' })).toBeNull()
    }, { timeout: 15_000 })
  })

  it('UX612: successful join requests a fresh desk read even when a desk read is already running', async () => {
    const user = userEvent.setup()
    await seedPastedCampaign(bridge!.homes, {
      source: 'promotefun',
      url: 'https://promote.fun/campaigns/refresh-join',
      title: 'Refresh On Join',
      cpm: '2.50'
    })

    let feedHandle = { read: () => {}, reading: true }
    render(<CampaignsHost onFeed={(f) => { feedHandle = f }} />)
    const group = await screen.findByRole('group', { name: 'Actions for Refresh On Join' }, { timeout: 15_000 })
    await waitFor(() => expect(feedHandle.reading).toBe(false))

    let releaseRead!: () => void
    let enteredGate!: () => void
    const atGate = new Promise<void>((res) => { enteredGate = res })
    bridge!.setDeskGate(() => {
      enteredGate()
      return new Promise<void>((res) => { releaseRead = res })
    })
    const readsBeforeJoin = bridge!.calls.filter((c) => c.cmd === 'desk_read').length
    feedHandle.read()
    await atGate

    await user.click(within(group).getByRole('button', { name: 'I joined' }))
    // Wait until join + loadProfit completed and Campaigns attempted its post-join refresh while the old read is still in flight
    await waitFor(() => {
      expect(screen.getByText(/Marked joined: Refresh On Join\./)).toBeTruthy()
      const btn = within(screen.getByRole('group', { name: 'Actions for Refresh On Join' })).queryByRole('button', { name: 'Saving...' })
      expect(btn).toBeNull()
    }, { timeout: 15_000 })

    releaseRead()
    await waitFor(() => {
      expect(bridge!.calls.filter((c) => c.cmd === 'desk_read').length).toBeGreaterThanOrEqual(readsBeforeJoin + 2)
      expect(within(screen.getByRole('group', { name: 'Actions for Refresh On Join' })).queryByRole('button', { name: 'I joined' })).toBeNull()
    }, { timeout: 3_000 })
  })
})
