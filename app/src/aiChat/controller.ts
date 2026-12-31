// One conversation: turns, tool reads, Stop, buttons and history.
import { detectSecretInMessage } from '../chat/secrets'
import type { DeskAnswer } from '../desk/types'
import type { AiEngine, JobSummary } from '../types'
import { actionFor } from './actions'
import type { Offer } from './actions'
import { checkBlock, checkBlocks, MAX_BLOCKS, plain } from './check'
import { factsOf, runTool, TOOL_GUIDE, TOOL_NAMES, wrapResult } from './data'
import type { ChatData } from './data'
import { localAnswer, STARTERS } from './local'
import { evidenceOf } from './settle'
import type { ActionState, Block, Message, Session, ToolStep } from './types'

const MAX_MODEL_CALLS = 3
/** reads run in one turn; a call over this gets an error result */
const MAX_TOOLS_PER_TURN = 12
const MAX_MESSAGES = 60
const MAX_BYTES = 500_000

export interface TurnResponse {
  ok: boolean
  reply?: string
  tool_calls?: unknown[]
  blocks?: unknown[]
  code?: string
  error?: string
  top_up_url?: string | null
}

export interface ChatAdapter {
  engine: () => Promise<{ engine: AiEngine; issue: string | null; topUp?: string | null }>
  turn: (engine: AiEngine, messages: { role: 'user' | 'assistant'; content: string }[], facts: Record<string, unknown>, tools: unknown[]) => Promise<TurnResponse>
  cancel: () => Promise<unknown>
  /** reads the bot now */
  readBot?: () => Promise<DeskAnswer>
  load: () => Promise<{ ok: boolean; session: unknown | null }>
  save: (session: unknown) => Promise<unknown>
  reset: () => Promise<unknown>
}

export interface Snapshot extends Session {
  busy: boolean
  loaded: boolean
  notice: string | null
  /** why no AI answers, when none can */
  noAi: string | null
  /** the answer that is new, so it is shown as it arrives */
  fresh: string | null
}

/** blocks that draw no number from the bot, so they may stand after a failed read */
const UNREAD_OK = ['text', 'choices', 'steps', 'action']

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v)

let n = 0
const newId = () => `m${Date.now().toString(36)}-${++n}`

/** CHAT-16: a saved history is checked like anything else; what cannot be used is left out. */
export function restore(raw: unknown): Session {
  const empty: Session = { version: 1, messages: [], actions: {} }
  if (!isObj(raw) || !Array.isArray(raw.messages)) return empty
  const messages = raw.messages.flatMap((m): Message[] => {
    if (!isObj(m) || (m.role !== 'user' && m.role !== 'assistant') || typeof m.id !== 'string') return []
    const steps = Array.isArray(m.steps)
      ? m.steps.flatMap((s): ToolStep[] => (isObj(s) && typeof s.label === 'string' ? [{ label: plain(s.label, 100), status: s.status === 'done' ? 'done' : 'failed' }] : []))
      : []
    const e = isObj(m.error) && typeof m.error.text === 'string' ? { text: plain(m.error.text, 400), retry: plain(m.error.retry, 2000), connect: m.error.connect === true } : undefined
    return [{
      id: m.id,
      role: m.role,
      text: plain(m.text, 4000),
      // the owner's own message draws nothing; a block a changed file put there shows only as a refused line
      blocks: !Array.isArray(m.blocks) ? [] : m.role === 'user' ? checkBlocks(m.blocks).filter((b) => b.type === 'text') : m.blocks.slice(0, MAX_BLOCKS).map(checkBlock),
      steps,
      ...(e && { error: e }),
      ...(m.stopped === true && { stopped: true })
    }]
  })
  const actions: Record<string, ActionState> = {}
  if (isObj(raw.actions)) {
    for (const [key, v] of Object.entries(raw.actions)) {
      if (!isObj(v) || typeof v.note !== 'string') continue
      const meta = { ...(typeof v.at === 'number' ? { at: v.at } : {}), ...(typeof v.account === 'string' ? { account: v.account } : {}) }
      // one that was still running when the app closed may or may not have happened
      if (v.status === 'running') actions[key] = { status: 'unknown', note: 'The app closed while this ran, so its result is not known. It will not be sent again from here.', ...meta }
      else if (v.status === 'done' || v.status === 'failed' || v.status === 'unknown') actions[key] = { status: v.status, note: plain(v.note, 400), ...meta }
    }
  }
  return { version: 1, messages: messages.slice(-MAX_MESSAGES), actions }
}

export function fit(s: Session): Session {
  let messages = s.messages.slice(-MAX_MESSAGES)
  const size = () => new TextEncoder().encode(JSON.stringify({ ...s, messages }, null, 2)).length
  while (messages.length > 2 && size() > MAX_BYTES) messages = messages.slice(2)
  return { version: 1, messages, actions: s.actions }
}

/** what the model sees of earlier turns */
function historyOf(messages: Message[]) {
  return messages.slice(-12).flatMap((m) => {
    const shown = m.blocks.flatMap((b) => (b.type === 'campaign' ? [`campaign ${b.campaign}`] : b.type === 'compare' ? [`compare ${b.campaigns.join(' ')}`] : b.type === 'text' ? [] : [b.type]))
    const content = m.role === 'user' ? m.text : [m.text, shown.length ? `[shown: ${shown.join('; ')}]` : ''].filter(Boolean).join(' ')
    return content ? [{ role: m.role, content: content.slice(0, 2000) }] : []
  })
}

export class AiChatController {
  private session: Session = { version: 1, messages: [], actions: {} }
  private busy = false
  private loaded = false
  private loading: Promise<void> | null = null
  private notice: string | null = null
  private noAi: string | null = null
  private fresh: string | null = null
  /** a turn whose number is not this one was stopped or replaced */
  private gen = 0
  private listeners = new Set<() => void>()
  private snap: Snapshot
  data: ChatData | null = null
  /** puts a new reading of the bot into `data`, before it returns */
  onRead: (answer: DeskAnswer) => void = () => {}

  constructor(private adapter: ChatAdapter) {
    this.snap = this.take()
  }

  subscribe = (fn: () => void) => {
    this.listeners.add(fn)
    return () => {
      this.listeners.delete(fn)
    }
  }

  getSnapshot = () => this.snap

  private take(): Snapshot {
    return { ...this.session, busy: this.busy, loaded: this.loaded, notice: this.notice, noAi: this.noAi, fresh: this.fresh }
  }

  private emit() {
    this.snap = this.take()
    this.listeners.forEach((fn) => fn())
  }

  load(): Promise<void> {
    this.loading ??= (async () => {
      try {
        const r = await this.adapter.load()
        if (r.ok) {
          const saved = restore(r.session)
          // a message sent while the file was read must not lose what is in it
          this.session = { version: 1, messages: [...saved.messages, ...this.session.messages], actions: { ...saved.actions, ...this.session.actions } }
        }
      } catch {
        // CHAT-16: nothing to restore
      }
      this.loaded = true
      this.emit()
    })()
    void this.checkAi()
    return this.loading
  }

  async checkAi() {
    const info = await this.adapter.engine().catch(() => null)
    if (info) {
      this.noAi = info.issue
      this.emit()
    }
  }

  /** false when nothing was written; the chat on screen is not lost by that */
  private async persist(): Promise<boolean> {
    this.session = fit(this.session)
    try {
      const r = await this.adapter.save(this.session)
      return !(isObj(r) && r.ok === false)
    } catch {
      return false
    }
  }

  private patch(id: string, change: Partial<Message>) {
    this.session = { ...this.session, messages: this.session.messages.map((m) => (m.id === id ? { ...m, ...change } : m)) }
    this.emit()
  }

  /** `again`: sent by "Try again", which reads the bot before anything else */
  async send(raw: string, again = false): Promise<boolean> {
    const full = raw.trim()
    if (!full || this.busy) return false
    if (detectSecretInMessage(full)) {
      this.notice = 'That looks like a key, password or code. It was not sent or saved.'
      this.emit()
      return false
    }
    const text = full.slice(0, 4000)
    const gen = ++this.gen
    const answer: Message = { id: newId(), role: 'assistant', text: '', blocks: [], steps: [] }
    this.busy = true
    this.notice = null
    this.session = { ...this.session, messages: [...this.session.messages, { id: newId(), role: 'user', text, blocks: [], steps: [] }, answer] }
    this.emit()
    try {
      await this.answer(answer.id, text, gen, again)
    } catch (err) {
      if (gen === this.gen) this.patch(answer.id, { error: { text: `Something went wrong: ${plain(err instanceof Error ? err.message : String(err), 200)}`, retry: text } })
    }
    if (gen !== this.gen) return true
    this.busy = false
    this.fresh = answer.id
    this.emit()
    await this.persist()
    return true
  }

  private async answer(id: string, text: string, gen: number, again: boolean) {
    const info = await this.adapter.engine()
    if (gen !== this.gen) return
    this.noAi = info.issue
    if (!this.data) throw new Error('The data is not ready yet.')
    let data: ChatData = this.data
    let steps: ToolStep[] = []
    let hasRead = false
    /** CHAT-13: why the bot could not be read in this turn */
    let botDown: string | null = null
    const readBot = async () => {
      const a = await this.adapter.readBot?.().catch(() => null)
      if (!a || gen !== this.gen) return null
      this.onRead(a)
      data = this.data ?? data
      hasRead = true
      // no accounts is an answer, not a failed read
      if (a.ok || a.error === 'no_accounts') return null
      botDown = `The bot could not be read: ${plain(a.message || a.error, 200)}`
      return botDown
    }
    /** after a failed read no old number is drawn, and the failed step shows */
    const show = (blocks: Block[]) => {
      if (!botDown) return { blocks, steps }
      if (!steps.some((s) => s.status === 'failed')) steps = [{ label: 'Reading the bot', status: 'failed' }, ...steps]
      return { blocks: blocks.filter((b) => UNREAD_OK.includes(b.type)), steps }
    }
    if (info.issue) {
      await readBot()
      if (gen !== this.gen) return
      const found = localAnswer(text, data)
      this.patch(id, {
        ...(found
          ? { text: botDown ? '' : found.text, ...show(found.blocks) }
          : {
              text: 'No AI is connected, so I can only answer about campaigns, money, accounts, views and clips.',
              ...show([{ type: 'choices', options: STARTERS }, { type: 'action', action: 'connect_ai' }])
            }),
        ...(botDown ? { error: { text: botDown, retry: text } } : {})
      })
      return
    }
    if (again) await readBot()
    if (gen !== this.gen) return
    const messages = historyOf(this.session.messages.filter((m) => m.id !== id))
    // CHAT-6: reads are counted over the whole turn
    let reads = 0
    /** CHAT-13: why a read of this turn failed */
    let readFailed: string | null = botDown
    for (let call = 0; call < MAX_MODEL_CALLS; call++) {
      const facts = { ...factsOf(data), ...(botDown ? { money: null, bot_problem: botDown } : {}) }
      const res = await this.adapter.turn(info.engine, messages, facts, TOOL_GUIDE)
      if (gen !== this.gen) return
      if (!res.ok) {
        if (res.code === 'cancelled') return this.patch(id, { stopped: true })
        const connect = ['auth_required', 'needs_credit', 'claude_missing', 'bad_engine'].includes(res.code ?? '')
        await readBot()
        if (gen !== this.gen) return
        const found = localAnswer(text, data)
        const why = plain(res.error, 300) || 'The AI did not answer.'
        this.patch(id, {
          ...(found && { text: botDown ? '' : found.text, ...show(found.blocks) }),
          error: { text: botDown ? `${why} ${botDown}` : why, retry: text, connect, topUp: res.top_up_url ?? undefined }
        })
        return
      }
      const calls = (Array.isArray(res.tool_calls) ? res.tool_calls : [])
        .flatMap((c) => (isObj(c) && typeof c.name === 'string' ? [{ name: c.name.slice(0, 40), args: isObj(c.args) ? c.args : {} }] : []))
      if (!calls.length || call === MAX_MODEL_CALLS - 1) {
        const reply = calls.length && res.reply === 'Working on that now.' ? '' : plain(res.reply, 4000)
        const blocks: Block[] = checkBlocks(res.blocks)
        // a block asked for without a tool call still draws from a reading of this turn
        if (!hasRead && blocks.some((b) => !UNREAD_OK.includes(b.type))) readFailed = (await readBot()) ?? readFailed
        if (gen !== this.gen) return
        const error = readFailed ? { text: readFailed, retry: text } : reply || blocks.length ? undefined : { text: 'I could not finish that. Try asking for one thing.', retry: text }
        this.patch(id, { text: reply, ...show(blocks), ...(error && { error }) })
        return
      }
      // a tool answers from what was read before, so see that the bot can still be read
      const down = calls.some((c) => c.name !== 'accounts' && TOOL_NAMES.has(c.name)) ? await readBot() : null
      if (gen !== this.gen) return
      if (down) readFailed = down
      const results: string[] = []
      for (const c of calls) {
        let out: ReturnType<typeof runTool>
        try {
          // a real tool over the limit is not run; an unknown one keeps its own error
          if (TOOL_NAMES.has(c.name) && ++reads > MAX_TOOLS_PER_TURN) {
            results.push(wrapResult(c.name, { error: `Not run: at most ${MAX_TOOLS_PER_TURN} reads in one turn. Ask for it again.` }))
            continue
          }
          out = runTool(c.name, c.args, data)
          if (down && c.name !== 'accounts' && TOOL_NAMES.has(c.name)) out = { ok: false, label: out.label, result: { error: readFailed } }
        } catch {
          readFailed = `Could not read ${c.name}.`
          out = { ok: false, label: `Could not read ${c.name}`, result: { error: 'This read failed.' } }
        }
        steps = [...steps, { label: out.label, status: out.ok ? 'done' : 'failed' }]
        this.patch(id, { steps })
        results.push(wrapResult(c.name, out.result))
      }
      messages.push({ role: 'assistant', content: JSON.stringify({ tool_calls: calls }).slice(0, 2000) })
      messages.push({ role: 'user', content: `TOOL_RESULTS\n${results.join('\n')}` })
    }
  }

  stop() {
    if (!this.busy) return
    this.gen++
    this.busy = false
    void this.adapter.cancel().catch(() => undefined)
    const last = this.session.messages[this.session.messages.length - 1]
    if (last?.role === 'assistant') this.patch(last.id, { stopped: true })
    else this.emit()
    void this.persist()
  }

  async newChat() {
    this.stop()
    this.gen++
    // the history goes. CHAT-17: a running, unknown or done tap stays recorded, so its button stays locked.
    const actions = Object.fromEntries(Object.entries(this.session.actions).filter(([, a]) => a.status !== 'failed'))
    this.session = { version: 1, messages: [], actions }
    this.notice = null
    this.fresh = null
    this.emit()
    if (Object.keys(actions).length) await this.persist()
    else await this.adapter.reset().catch(() => undefined)
  }

  /** CHAT-7: called from a button, and from nowhere else. */
  async act(offer: Offer) {
    if (!offer.writes) {
      await offer.run()
      return
    }
    if (actionFor(offer, this.session.actions)) return
    const meta = { at: Date.now(), ...(offer.account ? { account: offer.account } : {}) }
    this.setAction(offer.key, { status: 'running', note: '', ...meta })
    // the tap is on disk before the write starts, so a restart can never repeat it
    if (!(await this.persist())) {
      this.setAction(offer.key, { status: 'failed', note: 'The tap could not be saved, so nothing was sent.' })
      return
    }
    let after: ActionState
    try {
      after = await offer.run()
    } catch (err) {
      after = { status: 'failed', note: err instanceof Error ? err.message : String(err) }
    }
    this.setAction(offer.key, { ...after, ...meta })
    await this.persist()
  }

  /** an unknown result is settled when the data proves the write happened */
  async settle(data: ChatData, jobs: JobSummary[]) {
    const settled = Object.entries(this.session.actions).flatMap(([key, a]): [string, ActionState][] => {
      if (a.status !== 'unknown') return []
      const { done } = evidenceOf(key, a, data, jobs)
      return done ? [[key, { status: 'done', note: done, at: a.at, ...(a.account ? { account: a.account } : {}) }]] : []
    })
    if (!settled.length) return
    this.session = { ...this.session, actions: { ...this.session.actions, ...Object.fromEntries(settled) } }
    this.emit()
    await this.persist()
  }

  private setAction(key: string, state: ActionState) {
    this.session = { ...this.session, actions: { ...this.session.actions, [key]: state } }
    this.emit()
  }
}
