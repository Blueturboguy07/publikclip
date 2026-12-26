// The two doors to the outside: the bot read (desk/source) and this computer's app (api).
// Every api method is recorded, so a test can tell what a click really did.
import { vi } from 'vitest'
import type { DeskAnswer, RawStatus } from '../src/desk/types'

export const bot = {
  read: vi.fn<() => Promise<DeskAnswer>>(),
  open: vi.fn<(url: string) => void>()
}
export const ok = (status: RawStatus): DeskAnswer => ({ ok: true, source: 'published', status })
export const failed = (message: string): DeskAnswer => ({ ok: false, error: 'read_failed', message })

export const calls: string[] = []
export const answers: Record<string, unknown> = {}

const defaults = (): Record<string, unknown> => ({
  setupState: { has_gemini_key: true, onboarded: true },
  researchStatus: { available: true, home: '/tmp/made-up' },
  researchList: { ok: true, last_run: null, cooldowns: [], suggestions: [] },
  connections: { ok: true, connections: [] },
  marketplaceCampaigns: { ok: true, counts: { total: 0, contentrewards: 0, clipster: 0, vyro: 0, beast_games: 0 }, campaigns: [] },
  marketplaceEarnings: { ok: true, total: 0, approved: 0, paid: 0, pending: 0, rejected: 0, accrued_gross_usd: 0, accrued_net_usd: 0, paid_usd: 0, by_marketplace: {}, submissions: [] },
  igOverview: null,
  igStatus: { connected: false },
  listJobs: [],
  publikStatus: null,
  publikRefresh: null,
  checkUpdate: { current: '0', latest: null, update_available: false, url: '' }
})


const NO_LOCAL_BOT = {
  ok: true,
  bot: { installed: false, running: null, pid: null, posting_on: false },
  llm: null,
  accounts: [],
  desk: null
}

/** Run jsdom tests as the real desktop app (Tauri runtime present, no local bot installed)
 *  so accounts/bridge.ts does not fall back to the browser-preview demo mock and
 *  editor/bridge.ts does not skip Tauri-gated reads. */
export function installTauriRuntime() {
  if (typeof window === 'undefined') return
  let cbId = 0
  const w = window as unknown as Record<string, unknown>
  w.isTauri = true
  w.__TAURI_EVENT_PLUGIN_INTERNALS__ = { unregisterListener() {} }
  w.__TAURI_INTERNALS__ = {
    metadata: { currentWindow: { label: 'main' }, currentWebview: { label: 'main', windowLabel: 'main' } },
    transformCallback: () => ++cbId,
    unregisterCallback() {},
    convertFileSrc: (p: string) => `asset://${p}`,
    invoke: async (cmd: string, args?: Record<string, unknown>) => {
      if (String(cmd).startsWith('plugin:event')) return ++cbId
      if (cmd === 'bot_app') {
        const verb = typeof args?.verb === 'string' ? args.verb : ''
        if (verb === 'status') return 'botStatus' in answers ? answers.botStatus : NO_LOCAL_BOT
        calls.push(`bot_app:${verb}`)
        return `bot_app:${verb}` in answers ? answers[`bot_app:${verb}`] : { ok: true }
      }
      if (cmd === 'ai_engine') {
        return { ok: true, engine: 'publik', claude_installed: false, has_gemini_key: true, bot: null }
      }
      calls.push(cmd)
      return cmd in answers ? answers[cmd] : { ok: true }
    }
  }
}

installTauriRuntime()

export function resetFakes() {
  installTauriRuntime()
  calls.length = 0
  for (const k of Object.keys(answers)) delete answers[k]
  Object.assign(answers, defaults())
  bot.read.mockReset()
  bot.open.mockReset()
}

export const fakeApi = new Proxy({} as Record<string, unknown>, {
  get(_t, name) {
    if (typeof name !== 'string' || name === 'then') return undefined
    if (name === 'fileUrl') return (p: string) => `asset://${p}`
    return async () => {
      calls.push(name)
      return name in answers ? answers[name] : { ok: true }
    }
  }
})

/** calls that change something on this computer or at a marketplace */
export const CHANGING = /^(igLink|igUnlink|igReject|igSync|researchRun|researchQueue|researchDismiss|researchRestore|researchMarkUsed|connectMarketplace|disconnect|marketplaceScout|marketplaceClipCampaign|marketplaceSubmitUrl|marketplaceSync|runJob|resumeJob)$/
export const changes = () => calls.filter(c => CHANGING.test(c))

// jsdom has neither of these; every browser engine the app runs in does.
if (typeof window !== 'undefined') {
  class Seen { observe() {} unobserve() {} disconnect() {} }
  globalThis.ResizeObserver ??= Seen as unknown as typeof ResizeObserver
  HTMLElement.prototype.scrollIntoView ??= () => {}
}

// jsdom has no modal dialogs. This does what the HTML standard says a browser does: showModal takes focus,
// close gives it back and fires "close", Escape fires "cancel" and closes unless that is refused.
if (typeof HTMLDialogElement !== 'undefined' && !HTMLDialogElement.prototype.showModal) {
  const before = new WeakMap<HTMLDialogElement, Element | null>()
  HTMLDialogElement.prototype.showModal = function () {
    before.set(this, document.activeElement)
    this.setAttribute('open', '')
    ;(this.querySelector<HTMLElement>('[autofocus], button, [href], input, select, textarea') ?? this).focus()
  }
  HTMLDialogElement.prototype.close = function () {
    if (!this.hasAttribute('open')) return
    this.removeAttribute('open')
    const back = before.get(this)
    if (back instanceof HTMLElement && back.isConnected) back.focus()
    this.dispatchEvent(new Event('close'))
  }
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape' || e.defaultPrevented) return
    const open = [...document.querySelectorAll('dialog[open]')].pop() as HTMLDialogElement | undefined
    if (open && open.dispatchEvent(new Event('cancel', { cancelable: true }))) open.close()
  })
}
