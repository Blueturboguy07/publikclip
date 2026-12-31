// @vitest-environment jsdom
// UX300: Marketplace posting mode controls, Vyro owner choice + terms warning,
// Promote.fun always person-led (zero controls), New clips independence, and AQ6 gesture channel.
import { act, cleanup, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ApprovalMode, BotMarketplaceSetting } from '../src/types'

const bridgeCalls: Array<{ cmd: string; verb?: string; args?: string[] }> = []
let marketplacesState: BotMarketplaceSetting[] = []
let modeSetOverride: ((args: string[]) => any) | null = null

function cloneMarkets(): BotMarketplaceSetting[] {
  return marketplacesState.map((m) => ({ ...m }))
}

vi.mock('@tauri-apps/api/core', () => ({
  isTauri: () => true,
  convertFileSrc: (p: string) => `asset://${p}`,
  invoke: async (cmd: string, payload?: Record<string, unknown>) => {
    if (String(cmd).startsWith('plugin:event')) return 1
    const verb = typeof payload?.verb === 'string' ? payload.verb : undefined
    const args = Array.isArray(payload?.args) ? (payload.args as string[]) : []
    bridgeCalls.push({ cmd, verb, args })

    if (cmd === 'bot_review_gesture') {
      if (verb === 'review-mode-set') {
        if (modeSetOverride) return modeSetOverride(args)
        const name = args[args.indexOf('--name') + 1]
        const mode = args[args.indexOf('--mode') + 1] as ApprovalMode
        const row = marketplacesState.find((m) => m.name === name)
        if (!row) return { ok: false, code: 'no_such_marketplace', error: 'Unknown marketplace.' }
        if (mode !== 'ask_first' && !row.terms_note && row.manual_reason) {
          return { ok: false, code: 'manual_required', error: row.manual_reason }
        }
        row.mode = mode
        if (name === 'vyro') {
          row.manual_reason = mode === 'automatic' ? '' : 'Vyro restricts automation. Post and hand in clips yourself.'
        }
        return { ok: true, marketplaces: cloneMarkets() }
      }
      return { ok: true }
    }

    if (cmd === 'bot_app') {
      if (verb === 'marketplaces-get') return { ok: true, marketplaces: cloneMarkets() }
      if (verb === 'marketplaces-set') {
        const name = args[args.indexOf('--name') + 1]
        const flag = args[args.indexOf('--new-clips') + 1] === 'true'
        const row = marketplacesState.find((m) => m.name === name)
        if (row) row.new_clips = flag
        return { ok: true, marketplaces: cloneMarkets() }
      }
      if (verb === 'review-list') return { ok: true, clips: [], count: 0 }
      if (verb === 'profit-ranking') return { ok: true, profile: 'balanced', enabled: true, items: [] }
      if (verb === 'status') {
        return {
          ok: true,
          time: new Date().toISOString(),
          loop: { alive: true },
          paused: false,
          accounts: [],
          campaigns: [],
          posts: [],
          recent_posts: [],
          blocks: [],
          errors: [],
          needs_you: [],
          earnings: { paid_usd: 0, est_usd: 0, views: 0, posts: 0, tracked: 0 }
        }
      }
      return { ok: true }
    }

    if (cmd === 'desk_read') {
      return {
        ok: true,
        source: 'local',
        status: {
          time: new Date().toISOString(),
          loop: { alive: true },
          paused: false,
          accounts: [],
          campaigns: [],
          posts: [],
          recent_posts: [],
          blocks: [],
          errors: [],
          needs_you: [],
          earnings: { paid_usd: 0, est_usd: 0, views: 0, posts: 0, tracked: 0 }
        }
      }
    }
    if (cmd === 'research_status') {
      return { available: true, binary: 'autoclip', reason: null }
    }
    if (cmd === 'research_tool' || cmd === 'marketplace_status') {
      return {
        ok: true,
        connections: [
          { marketplace: 'clipster', status: 'connected', last_checked_at: new Date().toISOString() },
          { marketplace: 'vyro', status: 'connected', last_checked_at: new Date().toISOString() },
          { marketplace: 'contentrewards', status: 'connected', last_checked_at: new Date().toISOString() },
          { marketplace: 'promotefun', status: 'not_connected', last_checked_at: null }
        ]
      }
    }
    if (cmd === 'marketplace_campaigns') return { ok: true, campaigns: [] }
    return { ok: true }
  }
}))

vi.mock('@tauri-apps/api/event', () => ({
  listen: async () => () => {}
}))

vi.mock('@tauri-apps/plugin-opener', () => ({
  openUrl: vi.fn(async () => {}),
  revealItemInDir: vi.fn(async () => {})
}))

import Campaigns from '../src/components/Campaigns'
import { useDesk } from '../src/desk/useDesk'
import { useMarket } from '../src/desk/useMarket'

function makeDefaultMarketplaces(): BotMarketplaceSetting[] {
  return [
    {
      name: 'clipster',
      new_clips: true,
      mode: 'automatic',
      manual_reason: '',
      terms_note: ''
    },
    {
      name: 'vyro',
      new_clips: true,
      mode: 'ask_first',
      manual_reason: 'Vyro restricts automation. Post and hand in clips yourself.',
      terms_note: "Vyro's terms restrict automated posting. Use Automatic only if you are allowed to."
    },
    {
      name: 'contentrewards',
      new_clips: true,
      mode: 'ask_first',
      manual_reason: '',
      terms_note: ''
    },
    {
      name: 'promotefun',
      new_clips: true,
      mode: 'ask_first',
      manual_reason: 'Promote.fun bans bots. Post and hand in clips yourself.',
      terms_note: ''
    }
  ]
}

function CampaignsHost() {
  const feed = useDesk()
  const market = useMarket()
  return (
    <Campaigns
      feed={feed}
      market={market}
      go={vi.fn()}
      find={null}
      onClipCampaign={vi.fn()}
    />
  )
}

async function flush() {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
}

async function renderPlatforms() {
  render(<CampaignsHost />)
  await flush()
  await flush()
  // Open Platforms section if collapsed
  const platformsBtn = screen.queryByRole('button', { name: /Platforms/i })
  if (platformsBtn && platformsBtn.getAttribute('aria-expanded') === 'false') {
    await act(async () => {
      platformsBtn.click()
    })
    await flush()
  }
}

let trustNextEvent = false
const origAddEventListener = EventTarget.prototype.addEventListener
const wrappedListeners = new WeakMap<EventListenerOrEventListenerObject, EventListener>()

EventTarget.prototype.addEventListener = function (
  type: string,
  listener: EventListenerOrEventListenerObject | null,
  options?: boolean | AddEventListenerOptions
) {
  if (!listener) return origAddEventListener.call(this, type, listener, options)
  let wrapped = wrappedListeners.get(listener)
  if (!wrapped) {
    wrapped = function (this: unknown, ev: Event) {
      const passed = trustNextEvent
        ? new Proxy(ev, {
            get(target, prop) {
              if (prop === 'isTrusted') return true
              const val = Reflect.get(target, prop, target)
              return typeof val === 'function' ? val.bind(target) : val
            }
          })
        : ev
      if (typeof listener === 'function') return listener.call(this, passed)
      return listener.handleEvent(passed)
    }
    wrappedListeners.set(listener, wrapped)
  }
  return origAddEventListener.call(this, type, wrapped, options)
}

function changeSelect(select: HTMLSelectElement, value: string, trusted: boolean) {
  const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')!.set!
  setter.call(select, value)
  const evt = new Event('change', { bubbles: true })
  trustNextEvent = trusted
  try {
    select.dispatchEvent(evt)
  } finally {
    trustNextEvent = false
  }
}

function findMarketplaceRow(label: string | RegExp): HTMLLIElement {
  const strongs = screen.getAllByText(label, { selector: 'strong' })
  const li = strongs[0].closest('li')
  if (!li) throw new Error(`No <li> found for marketplace ${String(label)}`)
  return li as HTMLLIElement
}

beforeEach(() => {
  ;(window as any).__TAURI_INTERNALS__ = {}
  bridgeCalls.length = 0
  modeSetOverride = null
  marketplacesState = makeDefaultMarketplaces()
})

afterEach(cleanup)

describe('UX300 marketplace posting mode controls', () => {
  it('renders 1 mode control for Clipster, Content Rewards, and Vyro (with terms warning), and 0 for Promote.fun', async () => {
    await renderPlatforms()

    // Clipster: 1 mode control, no terms warning, no manual reason
    const clipsterRow = findMarketplaceRow('Clipster')
    const clipsterSelects = within(clipsterRow).getAllByRole('combobox')
    expect(clipsterSelects).toHaveLength(1)
    expect((clipsterSelects[0] as HTMLSelectElement).value).toBe('automatic')

    // Content Rewards: 1 mode control
    const crRow = findMarketplaceRow('Content Rewards')
    const crSelects = within(crRow).getAllByRole('combobox')
    expect(crSelects).toHaveLength(1)
    expect((crSelects[0] as HTMLSelectElement).value).toBe('ask_first')

    // Vyro: 1 mode control (owner choice) AND terms_note warning visible beside the control
    const vyroRow = findMarketplaceRow('Vyro')
    const vyroSelects = within(vyroRow).getAllByRole('combobox')
    expect(vyroSelects).toHaveLength(1)
    expect((vyroSelects[0] as HTMLSelectElement).value).toBe('ask_first')
    expect(vyroRow.textContent).toContain("Vyro's terms restrict automated posting. Use Automatic only if you are allowed to.")

    // Promote.fun: 0 mode controls; shows Ask me first and the manual reason
    const pfRow = findMarketplaceRow(/promote\.?fun/i)
    expect(within(pfRow).queryAllByRole('combobox')).toHaveLength(0)
    expect(pfRow.textContent).toContain('Ask me first')
    expect(pfRow.textContent).toContain('Promote.fun bans bots. Post and hand in clips yourself.')
  })

  it('lets the user switch Vyro to Automatic and back via bot_review_gesture while keeping the terms warning in both modes', async () => {
    await renderPlatforms()

    const vyroRow = findMarketplaceRow('Vyro')
    const vyroSelect = within(vyroRow).getByRole('combobox', { name: /Posting mode for Vyro/i }) as HTMLSelectElement
    expect(vyroSelect.value).toBe('ask_first')
    expect(vyroRow.textContent).toContain("Vyro's terms restrict automated posting.")

    // Switch Vyro to Automatic via trusted event
    await act(async () => {
      changeSelect(vyroSelect, 'automatic', true)
    })
    await flush()

    const gestureCalls = bridgeCalls.filter((c) => c.cmd === 'bot_review_gesture' && c.verb === 'review-mode-set')
    expect(gestureCalls).toHaveLength(1)
    expect(gestureCalls[0].args).toEqual(['--name', 'vyro', '--mode', 'automatic'])
    // Must NEVER route review-mode-set through generic bot_app
    expect(bridgeCalls.filter((c) => c.cmd === 'bot_app' && c.verb === 'review-mode-set')).toHaveLength(0)

    expect(vyroSelect.value).toBe('automatic')
    // Terms warning MUST remain visible next to the control in Automatic mode too
    expect(vyroRow.textContent).toContain("Vyro's terms restrict automated posting. Use Automatic only if you are allowed to.")

    // Switch Vyro back to Ask me first via trusted event
    await act(async () => {
      changeSelect(vyroSelect, 'ask_first', true)
    })
    await flush()

    const allModeCalls = bridgeCalls.filter((c) => c.cmd === 'bot_review_gesture' && c.verb === 'review-mode-set')
    expect(allModeCalls).toHaveLength(2)
    expect(allModeCalls[1].args).toEqual(['--name', 'vyro', '--mode', 'ask_first'])
    expect(vyroSelect.value).toBe('ask_first')
    expect(vyroRow.textContent).toContain("Vyro's terms restrict automated posting.")
  })

  it('refuses untrusted synthetic events on mode controls without invoking bot_review_gesture (AQ6)', async () => {
    await renderPlatforms()

    const vyroRow = findMarketplaceRow('Vyro')
    const vyroSelect = within(vyroRow).getByRole('combobox', { name: /Posting mode for Vyro/i }) as HTMLSelectElement

    await act(async () => {
      changeSelect(vyroSelect, 'automatic', false)
    })
    await flush()

    expect(bridgeCalls.filter((c) => c.cmd === 'bot_review_gesture')).toHaveLength(0)
    expect(screen.getByText(/Use the button in PublikClip/i)).toBeTruthy()
  })

  it('keeps New clips switch and posting mode completely independent', async () => {
    await renderPlatforms()

    const clipsterRow = findMarketplaceRow('Clipster')
    const newClipsSwitch = within(clipsterRow).getByRole('switch', { name: /New clips for Clipster/i })
    const modeSelect = within(clipsterRow).getByRole('combobox', { name: /Posting mode for Clipster/i }) as HTMLSelectElement

    // Change mode to ask_first -> new_clips stays true
    await act(async () => {
      changeSelect(modeSelect, 'ask_first', true)
    })
    await flush()
    expect(modeSelect.value).toBe('ask_first')
    expect(newClipsSwitch.getAttribute('aria-checked')).toBe('true')

    // Toggle New clips off -> mode stays ask_first
    await act(async () => {
      newClipsSwitch.click()
    })
    await flush()
    expect(newClipsSwitch.getAttribute('aria-checked')).toBe('false')
    expect(modeSelect.value).toBe('ask_first')

    // Toggle New clips back on -> mode STILL stays ask_first
    await act(async () => {
      newClipsSwitch.click()
    })
    await flush()
    expect(newClipsSwitch.getAttribute('aria-checked')).toBe('true')
    expect(modeSelect.value).toBe('ask_first')
  })

  it('surfaces a plain error and preserves prior mode if review-mode-set fails', async () => {
    modeSetOverride = () => ({ ok: false, code: 'manual_required', error: 'Could not save posting mode.' })
    await renderPlatforms()

    const vyroRow = findMarketplaceRow('Vyro')
    const vyroSelect = within(vyroRow).getByRole('combobox', { name: /Posting mode for Vyro/i }) as HTMLSelectElement

    await act(async () => {
      changeSelect(vyroSelect, 'automatic', true)
    })
    await flush()

    expect(screen.getByText(/Could not save posting mode/i)).toBeTruthy()
    expect(marketplacesState.find((m) => m.name === 'vyro')?.mode).toBe('ask_first')
  })
})
