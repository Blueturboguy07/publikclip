/**
 * Single adapter isolating every detail left open by CHAT-1 to CHAT-20 in docs/INVARIANTS.md.
 * If the implementation picks a different export path, IPC wrapper, or control label,
 * update only this file.
 */
import { screen, within } from '@testing-library/react'

export const LISTED_BLOCK_TYPES = [
  'overview',
  'money',
  'health',
  'campaign',
  'campaign_list',
  'compare',
  'clips',
  'views',
  'steps',
  'choices',
  'action'
] as const

export const ALL_VALID_BLOCK_TYPES = [...LISTED_BLOCK_TYPES, 'text'] as const

export const LISTED_ACTIONS = [
  'join',
  'work',
  'skip',
  'make_clips',
  'queue',
  'post_now',
  'add_campaign',
  'connect_account',
  'connect_ai'
] as const

export const WRITE_ACTIONS = [
  'join',
  'work',
  'skip',
  'make_clips',
  'queue',
  'post_now'
] as const

export const LISTED_TOOLS = [
  'overview',
  'money',
  'accounts',
  'campaigns',
  'campaign',
  'clips',
  'views'
] as const

export const ALLOWED_BLOCK_FIELDS: Record<string, readonly string[]> = {
  overview: ['type'],
  money: ['type'],
  health: ['type', 'account'],
  campaign: ['type', 'campaign'],
  campaign_list: ['type', 'filter'],
  compare: ['type', 'campaigns'],
  clips: ['type', 'campaign', 'account', 'state'],
  views: ['type', 'account', 'days'],
  steps: ['type', 'items'],
  choices: ['type', 'options'],
  action: ['type', 'action', 'campaign', 'clip', 'account'],
  // Undefined in contract: exact text property name on a fallback text block.
  text: ['type', 'text', 'content', 'message']
}

// Undefined in contract: exact module path inside app/src/aiChat exporting checkBlock.
const CHECK_BLOCK_CANDIDATES = [
  '../src/aiChat/check',
  '../src/aiChat/index',
  '../src/aiChat/blocks',
  '../src/aiChat/validate',
  '../src/aiChat/schema',
  '../src/aiChat/AiChat'
]

export type CheckBlockFn = (input: unknown) => Record<string, unknown>

export async function loadCheckBlock(): Promise<CheckBlockFn> {
  const tried: string[] = []
  for (const rel of CHECK_BLOCK_CANDIDATES) {
    tried.push(rel)
    try {
      const mod = (await import(/* @vite-ignore */ rel)) as Record<string, unknown>
      if (typeof mod.checkBlock === 'function') {
        return mod.checkBlock as CheckBlockFn
      }
    } catch {
      // Try next candidate path.
    }
  }
  throw new Error(
    `CHAT-5: checkBlock(b) not found in app/src/aiChat (tried: ${tried.join(', ')})`
  )
}

export interface ModelTurnPayload {
  reply: string
  tool_calls?: { name: string; args?: Record<string, unknown> }[]
  blocks?: unknown[]
}

export interface ParsedTurnArgs {
  engine: string
  messages: { role: string; content: string }[]
  factsJson: unknown
  toolsJson: unknown
}

// Undefined in contract: whether ai_chat_turn wraps payload with { ok: true, ... } like chat_setup_turn.
export function formatTurnOk(payload: ModelTurnPayload) {
  return {
    ok: true,
    reply: payload.reply,
    tool_calls: payload.tool_calls ?? [],
    blocks: payload.blocks ?? []
  }
}

export function formatTurnError(code: string, error: string) {
  return { ok: false, code, error }
}

// Handles both camelCase (Tauri JS standard) and snake_case invoke args.
export function parseTurnArgs(raw: Record<string, unknown> = {}): ParsedTurnArgs {
  const messages = Array.isArray(raw.messages)
    ? (raw.messages as { role: string; content: string }[])
    : []
  return {
    engine: String(raw.engine ?? ''),
    messages,
    factsJson: raw.factsJson ?? raw.facts_json ?? null,
    toolsJson: raw.toolsJson ?? raw.tools_json ?? null
  }
}

// Undefined in contract: exact ai_chat_load / ai_chat_save response envelope and session field names.
export function wrapLoadSession(session: unknown) {
  return { ok: true, session }
}

export function corruptedLoadResponse(mode: 'error' | 'string' | 'null-array' | 'bad-shape') {
  if (mode === 'error') return { ok: false, code: 'corrupt', error: 'Could not read saved chat.' }
  if (mode === 'string') return { ok: true, session: '{{{not json' }
  if (mode === 'null-array') return { ok: true, session: { messages: 'not-an-array' } }
  return { ok: true, session: [1, 2, 3] }
}

export function unwrapSavedSession(args: Record<string, unknown> = {}): unknown {
  return 'session' in args ? args.session : args
}

export function extractSavedMessages(session: unknown): unknown[] {
  if (!session || typeof session !== 'object') return []
  const obj = session as Record<string, unknown>
  if (Array.isArray(obj.messages)) return obj.messages
  if (Array.isArray(obj.turns)) return obj.turns
  if (Array.isArray(obj.items)) return obj.items
  return []
}

// Undefined in contract: exact character bound for untrusted text fields sent to model.
export const MAX_UNTRUSTED_FIELD_LEN = 1200

// Undefined in contract: exact set of write commands beyond bot_app verbs.
const WRITE_BOT_VERBS = new Set([
  'campaign-joined',
  'campaign-set',
  'campaign-add',
  'campaign-remove',
  'clip-queue',
  'post-now',
  'clip-action',
  'bot-start',
  'bot-stop',
  'bot-pause',
  'bot-resume',
  'account-add',
  'account-set',
  'account-remove',
  'appeal-send',
  'clean-run',
  'adlabel-fix'
])

const WRITE_TAURI_COMMANDS = new Set([
  'marketplace_clip_campaign',
  'run_job',
  'resume_job',
  'delete_job',
  'research_queue',
  'save_gemini_key',
  'bot_review_gesture'
])

export function isWriteCommand(cmd: string, args: Record<string, unknown> = {}): boolean {
  if (WRITE_TAURI_COMMANDS.has(cmd)) return true
  if (cmd === 'bot_app') {
    const verb = String(args.verb ?? '')
    return WRITE_BOT_VERBS.has(verb)
  }
  return false
}

// UI locators for controls whose exact labels/placeholders are not fixed in the contract.
export function findChatNavButton(container: HTMLElement = document.body): HTMLButtonElement | null {
  const nav = container.querySelector('header, nav') ?? container
  const buttons = within(nav as HTMLElement).queryAllByRole('button')
  return (
    (buttons.find((b) => /^\s*chat\s*$/i.test(b.textContent ?? '')) as HTMLButtonElement | undefined) ??
    (buttons.find((b) => /^\s*chat\s*$/i.test(b.getAttribute('aria-label') ?? '')) as HTMLButtonElement | undefined) ??
    null
  )
}

export function findComposer(): HTMLTextAreaElement | HTMLInputElement | null {
  const boxes = screen.queryAllByRole('textbox')
  const visible = boxes.filter((el) => !el.closest('dialog:not([open])'))
  return (
    (visible.find((el) => el.tagName === 'TEXTAREA') as HTMLTextAreaElement | undefined) ??
    (visible[0] as HTMLInputElement | undefined) ??
    null
  )
}

export function findSendButton(): HTMLButtonElement | null {
  return (
    (screen
      .queryAllByRole('button')
      .find((b) => /^(send|ask)$/i.test((b.textContent ?? '').trim()) || /^(send|ask)/i.test(b.getAttribute('aria-label') ?? '')) as
      | HTMLButtonElement
      | undefined) ?? null
  )
}

export function findStopButton(): HTMLButtonElement | null {
  return (
    (screen
      .queryAllByRole('button')
      .find((b) => /^stop\b/i.test((b.textContent ?? '').trim()) || /^stop\b/i.test(b.getAttribute('aria-label') ?? '')) as
      | HTMLButtonElement
      | undefined) ?? null
  )
}

export function findNewChatButton(): HTMLButtonElement | null {
  return (
    (screen
      .queryAllByRole('button')
      .find((b) => /new chat/i.test((b.textContent ?? '').trim()) || /new chat/i.test(b.getAttribute('aria-label') ?? '')) as
      | HTMLButtonElement
      | undefined) ?? null
  )
}

export function findRetryButton(root: HTMLElement = document.body): HTMLButtonElement | null {
  return (
    (within(root)
      .queryAllByRole('button')
      .find((b) => /try again|retry/i.test((b.textContent ?? '').trim())) as HTMLButtonElement | undefined) ?? null
  )
}

export function findBlocks(type?: string, root: HTMLElement = document.body): HTMLElement[] {
  const selector = type ? `[data-block="${type}"]` : '[data-block]'
  return [...root.querySelectorAll<HTMLElement>(selector)]
}

export function findActionButtons(action?: string, root: HTMLElement = document.body): HTMLButtonElement[] {
  const selector = action ? `[data-action="${action}"]` : '[data-action]'
  return [...root.querySelectorAll<HTMLButtonElement>(selector)]
}

/** The text of an element with a space between neighbouring text nodes, so word patterns can match. */
export function spacedText(el: Element | null | undefined): string {
  if (!el) return ''
  const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT)
  const parts: string[] = []
  while (walker.nextNode()) parts.push(walker.currentNode.textContent ?? '')
  return parts.join(' ').replace(/\s+/g, ' ').trim()
}

// Semantic matchers for copy whose exact phrasing is left open by the contract.
export const PATTERNS = {
  unknown: /\bunknown\b|not (yet )?(known|read|available|measured|reported)/i,
  notFound: /no (campaign|account) (by|with) that (name|link)|not found|no match|couldn't find|could not find|does not exist|no such|nothing matched/i,
  noAi: /no (usable )?(ai|model|engine)|connect.*ai|add.*key|sign in.*publik|ai.*not (set up|connected|available|ready)/i,
  secretBlocked: /secret|key|password|code|private|never paste|not sent|blocked/i,
  errorLine: /couldn't|could not|failed|error|offline|connection|unavailable|try again|unusable|problem/i,
  publicPost: /public|live|post now|publish/i,
  aiCredit: /credit|ai|cost|spend|balance/i,
  succeeded: /done|succeeded|marked|joined|queued|posted|working|skipped|started/i,
  failedStep: /failed|error|stopped/i
}

// State with zero usable AI engines for CHAT-12.
export function noAiInit() {
  return {
    llm: null as string | null,
    claude_installed: false,
    setup: { has_gemini_key: false, onboarded: true },
    // the shape publik_status has when this computer holds neither a publik key nor an own key
    publik: {
      signed_in: false,
      choice: null,
      provider: 'needs_own_key',
      has_gemini_key: false,
      balance_micros: null,
      plan: { kind: 'none', label: null },
      last_call: {},
      api_url: 'https://publik.example'
    },
    ollama: { running: false, models: [] as string[] }
  }
}
