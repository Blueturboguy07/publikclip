import type { AiEngine, AppealMode, BotPlatform, BusinessSocialKind, MarketplaceName, ProfitProfile } from '../types'
import { nextGuidedPrompt, runGuidedTurn } from './guidedFallback'
import { detectSecretInMessage } from './secrets'
import type { SecretDetection } from './secrets'
import {
  buildModelStateSnapshot,
  CHAT_TOOLS,
  isAlreadySatisfied,
  validateToolCall
} from './tools'
import {
  MAX_MODEL_TURNS,
  MAX_SETUP_COST_MICROS
} from './types'
import type {
  AiIssueBanner,
  ChatMessage,
  ChatSetupAdapter,
  ChatSetupSession,
  ChatStep,
  LiveSetupState,
  ValidatedToolCall
} from './types'
import { cleanUntrustedText } from './untrusted'

export interface ChatControllerSnapshot {
  session: ChatSetupSession
  liveState: LiveSetupState | null
  busy: boolean
  loading: boolean
  secretWarning: SecretDetection | null
  announcement: string
}

export interface ChatControllerOptions {
  maxTurns?: number
  maxCostMicros?: number
  pollIntervalMs?: number
  maxPollChecks?: number
}

type Listener = (snap: ChatControllerSnapshot) => void

let idCounter = 0
function nextId(prefix: string): string {
  idCounter += 1
  return `${prefix}-${Date.now().toString(36)}-${idCounter}`
}

export function createInitialSession(): ChatSetupSession {
  return {
    version: 1,
    messages: [
      {
        id: nextId('msg'),
        role: 'assistant',
        text: 'Tell me what you want to post, which accounts you have, and your site or handle. I will set up the app step by step and ask before turning posting on or starting the bot.',
        createdAt: Date.now()
      }
    ],
    steps: [],
    quickReplies: [
      'Gaming clips on YouTube and TikTok, 2 a day',
      'Connect YouTube',
      'Connect Vyro',
      'Use Publik API (recommended)'
    ],
    turnCount: 0,
    estimatedMicros: 0,
    completedKeys: [],
    guidedMode: false,
    guidedStage: 'welcome',
    finished: false,
    aiIssue: null,
    updatedAt: Date.now()
  }
}

export function detectPreTurnAiIssue(state: LiveSetupState): AiIssueBanner | null {
  if (state.engine === 'publik') {
    const p = state.publik
    if (p && p.last_call?.needs_credit) {
      return {
        code: 'needs_credit',
        message: 'Publik API wallet is empty. Add credit or continue with guided setup below.',
        actionLabel: 'Add credit',
        actionKind: 'add_credit',
        topUpUrl: p.last_call?.top_up_url ?? p.top_up_url ?? null
      }
    }
    if (p && p.signed_in && p.plan?.kind === 'none' && p.balance_micros !== null && p.balance_micros <= 0) {
      return {
        code: 'needs_credit',
        message: 'Publik API wallet has no credit left. Add credit or keep going with guided setup.',
        actionLabel: 'Add credit',
        actionKind: 'add_credit',
        topUpUrl: p.last_call?.top_up_url ?? p.top_up_url ?? null
      }
    }
  }
  if (state.engine === 'gemini' && !state.hasGeminiKey) {
    return {
      code: 'missing_key',
      message: 'No Gemini API key is saved yet. Add your key or switch to Publik API.',
      actionLabel: 'Enter Gemini key',
      actionKind: 'enter_gemini_key'
    }
  }
  if (state.engine === 'ollama' && !state.ollamaRunning) {
    return {
      code: 'ollama_unavailable',
      message: 'Local Ollama is not running. Switch to Publik API or continue with guided setup.',
      actionLabel: 'Switch to Publik API',
      actionKind: 'switch_publik'
    }
  }
  return null
}

function issueFromModelError(code: string | undefined, error: string | undefined, topUpUrl?: string | null): AiIssueBanner | null {
  const msg = error || 'AI is not available right now.'
  switch (code) {
    case 'needs_credit':
      return {
        code: 'needs_credit',
        message: 'Publik API needs more credit. Add credit or continue with guided setup.',
        actionLabel: 'Add credit',
        actionKind: 'add_credit',
        topUpUrl: topUpUrl ?? null
      }
    case 'missing_key':
      return {
        code: 'missing_key',
        message: 'No Gemini API key is saved. Enter your key or switch to Publik API.',
        actionLabel: 'Enter Gemini key',
        actionKind: 'enter_gemini_key'
      }
    case 'auth_required':
      return {
        code: 'auth_required',
        message: 'Publik API is not connected on this computer yet. Check AI settings or continue with guided setup.',
        actionLabel: 'Open AI settings',
        actionKind: 'open_ai_settings'
      }
    case 'claude_missing':
      return {
        code: 'claude_missing',
        message: 'Claude Code is not installed here. Switch to Publik API or continue with guided setup.',
        actionLabel: 'Switch to Publik API',
        actionKind: 'switch_publik'
      }
    case 'ollama_unavailable':
      return {
        code: 'ollama_unavailable',
        message: 'Local Ollama is not running. Switch to Publik API or continue with guided setup.',
        actionLabel: 'Switch to Publik API',
        actionKind: 'switch_publik'
      }
    case 'server_unreachable':
      return {
        code: 'server_unreachable',
        message: 'The AI server could not be reached. Continuing with guided setup.',
        actionLabel: 'Try AI again',
        actionKind: 'guided_only'
      }
    case 'rate_limited':
      return {
        code: 'rate_limited',
        message: 'AI rate limit reached. Continuing with guided setup.',
        actionLabel: 'Switch to Publik API',
        actionKind: 'switch_publik'
      }
    default:
      return {
        code: 'server_unreachable',
        message: `${msg} Continuing with guided setup.`,
        actionLabel: 'Open AI settings',
        actionKind: 'open_ai_settings'
      }
  }
}

export class ChatSetupController {
  private adapter: ChatSetupAdapter
  private maxTurns: number
  private maxCostMicros: number
  private pollIntervalMs: number
  private maxPollChecks: number

  private session: ChatSetupSession = createInitialSession()
  private liveState: LiveSetupState | null = null
  private busy = false
  private loading = true
  private secretWarning: SecretDetection | null = null
  private announcement = ''
  private runGen = 1
  private pollTimer: ReturnType<typeof setTimeout> | null = null
  private listeners = new Set<Listener>()

  constructor(adapter: ChatSetupAdapter, opts: ChatControllerOptions = {}) {
    this.adapter = adapter
    this.maxTurns = opts.maxTurns ?? MAX_MODEL_TURNS
    this.maxCostMicros = opts.maxCostMicros ?? MAX_SETUP_COST_MICROS
    this.pollIntervalMs = opts.pollIntervalMs ?? 900
    this.maxPollChecks = opts.maxPollChecks ?? 200
  }

  subscribe(fn: Listener): () => void {
    this.listeners.add(fn)
    fn(this.getSnapshot())
    return () => {
      this.listeners.delete(fn)
    }
  }

  getSnapshot(): ChatControllerSnapshot {
    return {
      session: this.session,
      liveState: this.liveState,
      busy: this.busy,
      loading: this.loading,
      secretWarning: this.secretWarning,
      announcement: this.announcement
    }
  }

  private emit(announce?: string): void {
    if (announce) {
      this.announcement = announce
    }
    const snap = this.getSnapshot()
    for (const fn of this.listeners) {
      fn(snap)
    }
  }

  private async persist(): Promise<void> {
    this.session = { ...this.session, updatedAt: Date.now() }
    try {
      await this.adapter.saveSession(this.session)
    } catch {
      // Persistence failure never breaks the live UI.
    }
  }

  private clearPoll(): void {
    if (this.pollTimer !== null) {
      clearTimeout(this.pollTimer)
      this.pollTimer = null
    }
  }

  async init(): Promise<void> {
    this.loading = true
    this.emit()
    const [saved, live] = await Promise.all([
      this.adapter.loadSession().catch(() => null),
      this.adapter.readLiveState().catch(() => null)
    ])
    this.liveState = live
    if (saved && saved.version === 1 && Array.isArray(saved.messages) && saved.messages.length > 0) {
      // Reconcile any stale running step after closing the app midway (CH9).
      const reconciledSteps = (saved.steps || []).map((st) =>
        st.status === 'running'
          ? {
              ...st,
              status: 'failed' as const,
              error: 'App closed before this step finished.',
              retryable: true
            }
          : st
      )
      this.session = {
        ...createInitialSession(),
        ...saved,
        steps: reconciledSteps
      }
      // Resume active sign-in polling if a sign-in step was still waiting.
      const waitingSignin = reconciledSteps.find((s) => s.status === 'needs_you' && s.signinSessionId)
      if (waitingSignin?.signinSessionId) {
        void this.pollSigninStep(waitingSignin.id, waitingSignin.signinSessionId, this.runGen)
      }
    } else {
      this.session = createInitialSession()
    }
    if (this.liveState) {
      const preIssue = detectPreTurnAiIssue(this.liveState)
      if (preIssue && this.session.aiIssue?.code !== 'cap_reached') {
        this.session = { ...this.session, aiIssue: preIssue }
      } else if (!preIssue && this.session.aiIssue && this.session.aiIssue.code !== 'cap_reached') {
        this.session = { ...this.session, aiIssue: null }
      }
    }
    this.loading = false
    await this.persist()
    this.emit('Chat setup ready.')
  }

  async refreshState(): Promise<LiveSetupState | null> {
    const live = await this.adapter.readLiveState().catch(() => this.liveState)
    this.liveState = live
    if (live) {
      const preIssue = detectPreTurnAiIssue(live)
      const curCode = this.session.aiIssue?.code
      const isLocalPreCode = curCode === 'needs_credit' || curCode === 'missing_key' || curCode === 'ollama_unavailable'
      if (preIssue && curCode !== 'cap_reached') {
        this.session = { ...this.session, aiIssue: preIssue }
      } else if (!preIssue && isLocalPreCode) {
        this.session = { ...this.session, aiIssue: null, guidedMode: false }
      }
    }
    this.emit()
    return live
  }

  clearSecretWarning(): void {
    this.secretWarning = null
    this.emit()
  }

  enableGuidedMode(): void {
    this.session = { ...this.session, guidedMode: true }
    if (this.liveState) {
      const prompt = nextGuidedPrompt(this.session.guidedStage, this.liveState)
      this.session = {
        ...this.session,
        quickReplies: prompt.quickReplies
      }
    }
    void this.persist()
    this.emit('Switched to guided setup.')
  }

  async retryAiMode(): Promise<void> {
    const live = await this.refreshState()
    if (!live) return
    const pre = detectPreTurnAiIssue(live)
    this.session = {
      ...this.session,
      guidedMode: Boolean(pre),
      aiIssue: pre
    }
    await this.persist()
    this.emit(pre ? pre.message : 'AI mode reconnected.')
  }

  /**
   * Immediately aborts any in-flight model call or tool/sign-in poll (CH10).
   */
  async stop(): Promise<void> {
    this.runGen += 1
    this.clearPoll()
    const waitingSignin = this.session.steps.find((s) => s.status === 'needs_you' && s.signinSessionId)
    this.session = {
      ...this.session,
      steps: this.session.steps.map((s) =>
        s.status === 'running'
          ? { ...s, status: 'failed', error: 'Stopped.', retryable: true }
          : s
      )
    }
    this.busy = false
    this.emit('Stopped.')
    await this.persist()
    void this.adapter.cancelModelTurn().catch(() => {})
    if (waitingSignin?.signinSessionId) {
      void this.cancelSigninStep(waitingSignin.id)
    }
  }

  async reset(): Promise<void> {
    this.runGen += 1
    this.clearPoll()
    this.busy = false
    this.secretWarning = null
    await this.adapter.resetSession().catch(() => false)
    this.session = createInitialSession()
    const live = await this.refreshState()
    if (live) {
      const pre = detectPreTurnAiIssue(live)
      if (pre) {
        this.session = { ...this.session, aiIssue: pre }
      }
    }
    await this.persist()
    this.emit('Started a fresh setup chat.')
  }

  finishSetup(): void {
    this.session = { ...this.session, finished: true }
    void this.persist()
    this.emit('Setup summary ready.')
  }

  private appendMessage(role: 'user' | 'assistant' | 'system', text: string): void {
    const clean = text.trim()
    if (!clean) return
    const msg: ChatMessage = {
      id: nextId('msg'),
      role,
      text: clean,
      createdAt: Date.now()
    }
    this.session = {
      ...this.session,
      messages: [...this.session.messages, msg]
    }
  }

  private upsertStep(step: ChatStep): void {
    const idx = this.session.steps.findIndex((s) => s.id === step.id)
    if (idx >= 0) {
      const next = [...this.session.steps]
      next[idx] = step
      this.session = { ...this.session, steps: next }
    } else {
      this.session = { ...this.session, steps: [...this.session.steps, step] }
    }
  }

  private markKeyDone(key: string): void {
    if (!this.session.completedKeys.includes(key)) {
      this.session = {
        ...this.session,
        completedKeys: [...this.session.completedKeys, key]
      }
    }
  }

  private checkCaps(): AiIssueBanner | null {
    if (this.session.turnCount >= this.maxTurns) {
      return {
        code: 'cap_reached',
        message: `Reached the ${this.maxTurns}-turn AI limit for one setup session. Continue with guided buttons or click Start over.`,
        actionLabel: 'Continue guided',
        actionKind: 'guided_only'
      }
    }
    if (this.session.estimatedMicros >= this.maxCostMicros) {
      const dollars = (this.maxCostMicros / 1_000_000).toFixed(2)
      return {
        code: 'cap_reached',
        message: `Reached the $${dollars} AI spend cap for one setup session. Continue with guided buttons or click Start over.`,
        actionLabel: 'Continue guided',
        actionKind: 'guided_only'
      }
    }
    return null
  }

  async sendMessage(rawText: string): Promise<{ sent: boolean; secretBlocked: SecretDetection | null }> {
    const text = rawText.trim()
    if (!text) return { sent: false, secretBlocked: null }

    // CH5: Block passwords, OTP codes, and API keys BEFORE storing or sending anywhere.
    const secret = detectSecretInMessage(text)
    if (secret) {
      this.secretWarning = secret
      this.emit(secret.guidance)
      return { sent: false, secretBlocked: secret }
    }

    this.secretWarning = null
    if (this.busy) {
      return { sent: false, secretBlocked: null }
    }

    const gen = this.runGen
    this.appendMessage('user', text)
    this.busy = true
    this.emit()
    await this.persist()

    try {
      const live = (await this.adapter.readLiveState().catch(() => this.liveState)) || this.liveState
      if (gen !== this.runGen) return { sent: true, secretBlocked: null }
      if (live) this.liveState = live

      const capIssue = this.checkCaps()
      const preIssue = this.liveState ? detectPreTurnAiIssue(this.liveState) : null

      if (capIssue || preIssue || this.session.guidedMode) {
        const issue = capIssue ?? preIssue ?? this.session.aiIssue
        this.session = {
          ...this.session,
          guidedMode: true,
          aiIssue: issue
        }
        await this.executeGuidedReply(text, gen)
        return { sent: true, secretBlocked: null }
      }

      await this.executeModelLoop(text, gen)
      return { sent: true, secretBlocked: null }
    } finally {
      if (gen === this.runGen) {
        this.busy = false
        await this.persist()
        this.emit()
      }
    }
  }

  private async executeGuidedReply(userText: string, gen: number): Promise<void> {
    if (!this.liveState) return
    const guided = runGuidedTurn(userText, this.session.guidedStage, this.liveState)
    if (gen !== this.runGen) return
    this.appendMessage('assistant', guided.reply)
    this.session = {
      ...this.session,
      guidedStage: guided.nextStage,
      quickReplies: guided.quickReplies,
      finished: guided.done ? true : this.session.finished
    }
    this.emit(guided.reply)
    await this.persist()

    if (guided.toolCalls.length > 0) {
      await this.processRawToolCalls(guided.toolCalls, gen)
      if (gen !== this.runGen) return
      if (this.liveState) {
        const nextPrompt = nextGuidedPrompt(this.session.guidedStage, this.liveState)
        this.session = { ...this.session, quickReplies: nextPrompt.quickReplies }
      }
    }
  }

  private async executeModelLoop(lastUserText: string, gen: number): Promise<void> {
    const MAX_ROUNDS_PER_MESSAGE = 3
    for (let round = 0; round < MAX_ROUNDS_PER_MESSAGE; round++) {
      if (gen !== this.runGen || !this.liveState) return

      const capIssue = this.checkCaps()
      if (capIssue) {
        this.session = { ...this.session, aiIssue: capIssue, guidedMode: true }
        this.appendMessage('assistant', capIssue.message)
        this.emit(capIssue.message)
        await this.persist()
        return
      }

      const history = this.session.messages
        .filter((m) => m.role === 'user' || m.role === 'assistant')
        .slice(-18)
        .map((m) => ({ role: m.role as 'user' | 'assistant', content: m.text }))

      const resp = await this.adapter.modelTurn({
        engine: this.liveState.engine,
        messages: history,
        stateJson: buildModelStateSnapshot(this.liveState),
        toolsJson: [...CHAT_TOOLS]
      })
      if (gen !== this.runGen) return

      if (!resp.ok) {
        if (resp.code === 'cancelled') return
        if (resp.code === 'secret_blocked') {
          this.secretWarning = {
            blocked: true,
            kind: 'api_key',
            guidance: resp.error || 'Never enter passwords, codes, or keys in chat.',
            action: 'open_key_modal'
          }
          this.emit(this.secretWarning.guidance)
          return
        }
        if (resp.code === 'bad_model_output') {
          const failStep: ChatStep = {
            id: nextId('step'),
            tool: 'invalid_tool',
            label: 'Read AI setup response',
            status: 'failed',
            error: resp.error || 'The AI returned a broken response.',
            args: {},
            idempotencyKey: `bad_output:${Date.now()}`,
            retryable: false,
            createdAt: Date.now()
          }
          this.upsertStep(failStep)
          // Fall back gracefully on broken output so the person can keep going.
          await this.executeGuidedReply(lastUserText, gen)
          return
        }
        const issue = issueFromModelError(resp.code, resp.error, resp.top_up_url)
        this.session = {
          ...this.session,
          aiIssue: issue,
          guidedMode: true
        }
        if (round === 0) {
          await this.executeGuidedReply(lastUserText, gen)
        } else if (issue) {
          this.appendMessage('assistant', issue.message)
          this.emit(issue.message)
        }
        return
      }

      this.session = {
        ...this.session,
        turnCount: this.session.turnCount + 1,
        estimatedMicros: this.session.estimatedMicros + Math.max(0, Number(resp.cost_micros || 0)),
        quickReplies: Array.isArray(resp.quick_replies) && resp.quick_replies.length > 0
          ? resp.quick_replies.slice(0, 5)
          : this.session.quickReplies,
        finished: resp.done ? true : this.session.finished
      }

      if (resp.reply) {
        this.appendMessage('assistant', resp.reply)
        this.emit(resp.reply)
      }
      await this.persist()

      const calls = Array.isArray(resp.tool_calls) ? resp.tool_calls : []
      if (calls.length === 0) {
        return
      }

      const outcome = await this.processRawToolCalls(calls, gen)
      if (gen !== this.runGen) return
      if (outcome.waitingForHuman || outcome.ranCount === 0) {
        return
      }
      // Continue loop so model observes the refreshed real app state (CH7).
    }
  }

  private async processRawToolCalls(
    rawCalls: unknown[],
    gen: number
  ): Promise<{ ranCount: number; waitingForHuman: boolean }> {
    let ranCount = 0
    let waitingForHuman = false
    const capped = rawCalls.slice(0, 6)

    for (const raw of capped) {
      if (gen !== this.runGen || !this.liveState) break
      const check = validateToolCall(raw, this.liveState)
      if (!check.ok) {
        // CH2: Invalid or forbidden model tool call is blocked and shown transparently.
        const blocked: ChatStep = {
          id: nextId('step'),
          tool: 'invalid_tool',
          label: `Blocked action: ${cleanUntrustedText(check.toolName, 48)}`,
          status: 'failed',
          error: check.error,
          args: {},
          idempotencyKey: `blocked:${Date.now()}`,
          retryable: false,
          createdAt: Date.now()
        }
        this.upsertStep(blocked)
        this.emit(check.error)
        await this.persist()
        continue
      }

      const call = check.call

      // CH8: Never run the exact same already-satisfied step twice.
      if (isAlreadySatisfied(call, this.liveState, this.session.completedKeys)) {
        const skipped: ChatStep = {
          id: nextId('step'),
          tool: call.name,
          label: call.label,
          status: 'done',
          detail: 'Already set in the app (skipped duplicate step).',
          args: call.args,
          idempotencyKey: call.idempotencyKey,
          createdAt: Date.now()
        }
        this.upsertStep(skipped)
        await this.persist()
        continue
      }

      // CH4: Gated actions MUST wait for an explicit human click.
      if (call.confirm) {
        const pending: ChatStep = {
          id: nextId('step'),
          tool: call.name,
          label: call.label,
          status: 'needs_you',
          detail: call.confirm.detail,
          args: call.args,
          idempotencyKey: call.idempotencyKey,
          confirm: call.confirm,
          retryable: false,
          createdAt: Date.now()
        }
        this.upsertStep(pending)
        waitingForHuman = true
        this.emit(`Needs your confirmation: ${call.confirm.title}`)
        await this.persist()
        continue
      }

      const res = await this.executeValidatedCall(call, null, gen)
      if (gen !== this.runGen) break
      if (res.waitingForHuman) {
        waitingForHuman = true
      }
      if (res.ran) {
        ranCount += 1
      }
    }

    return { ranCount, waitingForHuman }
  }

  async confirmStep(stepId: string): Promise<void> {
    const step = this.session.steps.find((s) => s.id === stepId)
    if (!step || step.status !== 'needs_you' || !step.confirm || step.tool === 'invalid_tool') return
    if (!this.liveState) {
      await this.refreshState()
    }
    if (!this.liveState) return

    const check = validateToolCall({ name: step.tool, args: step.args }, this.liveState)
    if (!check.ok) {
      this.upsertStep({
        ...step,
        status: 'failed',
        error: check.error,
        confirm: null,
        retryable: false
      })
      await this.persist()
      this.emit(check.error)
      return
    }

    const gen = this.runGen
    this.busy = true
    this.emit()
    try {
      await this.executeValidatedCall({ ...check.call, confirm: null }, step.id, gen)
    } finally {
      if (gen === this.runGen) {
        this.busy = false
        await this.persist()
        this.emit()
      }
    }
  }

  async cancelConfirmation(stepId: string): Promise<void> {
    const step = this.session.steps.find((s) => s.id === stepId)
    if (!step || step.status !== 'needs_you') return
    this.upsertStep({
      ...step,
      status: 'failed',
      error: 'Cancelled by you. Nothing was changed.',
      confirm: null,
      retryable: true
    })
    await this.persist()
    this.emit('Action cancelled.')
  }

  async retryStep(stepId: string): Promise<void> {
    const step = this.session.steps.find((s) => s.id === stepId)
    if (!step || step.status !== 'failed' || !step.retryable || step.tool === 'invalid_tool') return
    if (!this.liveState) {
      await this.refreshState()
    }
    if (!this.liveState) return

    const check = validateToolCall({ name: step.tool, args: step.args }, this.liveState)
    if (!check.ok) {
      this.upsertStep({ ...step, error: check.error, retryable: false })
      await this.persist()
      this.emit(check.error)
      return
    }
    if (check.call.confirm) {
      this.upsertStep({
        ...step,
        status: 'needs_you',
        error: undefined,
        detail: check.call.confirm.detail,
        confirm: check.call.confirm
      })
      await this.persist()
      this.emit(`Needs your confirmation: ${check.call.confirm.title}`)
      return
    }

    const gen = this.runGen
    this.busy = true
    this.emit()
    try {
      await this.executeValidatedCall(check.call, step.id, gen)
    } finally {
      if (gen === this.runGen) {
        this.busy = false
        await this.persist()
        this.emit()
      }
    }
  }

  async pickSigninChannel(stepId: string, channelId: string, handle?: string): Promise<void> {
    const step = this.session.steps.find((s) => s.id === stepId)
    if (!step || !step.signinSessionId) return
    const gen = this.runGen
    this.clearPoll()
    this.upsertStep({ ...step, status: 'running', detail: 'Saving chosen channel...', channels: undefined })
    this.emit()
    const res = await this.adapter.pickAccountChannel(step.signinSessionId, channelId, handle)
    if (gen !== this.runGen) return
    if (!res.ok) {
      this.upsertStep({
        ...step,
        status: 'failed',
        error: res.error || 'Could not pick that channel.',
        signinSessionId: null,
        retryable: true
      })
      await this.persist()
      this.emit(res.error || 'Channel pick failed.')
      return
    }
    await this.refreshState()
    this.markKeyDone(step.idempotencyKey)
    this.upsertStep({
      ...step,
      status: 'done',
      detail: res.handle ? `Connected ${res.handle}.` : 'Channel connected.',
      signinSessionId: null,
      channels: undefined,
      retryable: false
    })
    await this.persist()
    this.emit('Account connected.')
  }

  async cancelSigninStep(stepId: string): Promise<void> {
    const step = this.session.steps.find((s) => s.id === stepId)
    if (!step) return
    this.clearPoll()
    if (step.signinSessionId) {
      await this.adapter.cancelAccountSignin(step.signinSessionId).catch(() => ({ ok: false }))
    }
    this.upsertStep({
      ...step,
      status: 'failed',
      error: 'Sign-in was cancelled.',
      signinSessionId: null,
      channels: undefined,
      retryable: true
    })
    await this.persist()
    this.emit('Sign-in cancelled.')
  }

  private async pollSigninStep(stepId: string, sessionId: string, gen: number, checkNum = 0): Promise<void> {
    if (gen !== this.runGen) return
    if (checkNum >= this.maxPollChecks) {
      const step = this.session.steps.find((s) => s.id === stepId)
      if (step && step.status === 'needs_you') {
        this.upsertStep({
          ...step,
          status: 'failed',
          error: 'Sign-in timed out. Try again when ready.',
          signinSessionId: null,
          retryable: true
        })
        await this.persist()
        this.emit('Sign-in timed out.')
      }
      return
    }

    const res: Awaited<ReturnType<ChatSetupAdapter['pollAccountSignin']>> = await this.adapter.pollAccountSignin(sessionId).catch(() => ({ ok: false, error: 'Could not read sign-in status.' }))
    if (gen !== this.runGen) return
    const step = this.session.steps.find((s) => s.id === stepId)
    if (!step || step.status !== 'needs_you') return

    if (!res.ok) {
      this.upsertStep({
        ...step,
        status: 'failed',
        error: res.error || 'Could not check sign-in progress.',
        signinSessionId: null,
        retryable: true
      })
      await this.persist()
      this.emit(res.error || 'Sign-in failed.')
      return
    }

    const st = res.status || ''
    if (st === 'connected' || st === 'done') {
      await this.refreshState()
      this.markKeyDone(step.idempotencyKey)
      this.upsertStep({
        ...step,
        status: 'done',
        detail: res.handleSeen ? `Connected @${res.handleSeen.replace(/^@/, '')}.` : 'Account signed in.',
        signinSessionId: null,
        channels: undefined,
        retryable: false
      })
      await this.persist()
      this.emit('Account connected.')
      return
    }
    if (st === 'pick_channel' && Array.isArray(res.channels) && res.channels.length > 0) {
      this.upsertStep({
        ...step,
        status: 'needs_you',
        detail: 'Pick which YouTube channel to connect:',
        channels: res.channels
      })
      await this.persist()
      this.emit('Pick a YouTube channel to finish connecting.')
      return
    }
    if (st === 'cancelled' || st === 'closed' || st === 'error' || st === 'wrong_account') {
      const msg =
        res.error ||
        (st === 'closed'
          ? 'The sign-in window closed before sign-in finished.'
          : st === 'cancelled'
            ? 'Sign-in was cancelled.'
            : 'Sign-in did not finish.')
      this.upsertStep({
        ...step,
        status: 'failed',
        error: msg,
        signinSessionId: null,
        channels: undefined,
        retryable: true
      })
      await this.persist()
      this.emit(msg)
      return
    }

    // Still waiting for user inside browser window
    if (res.detail && res.detail !== step.detail) {
      this.upsertStep({ ...step, detail: res.detail })
      this.emit()
    }
    this.pollTimer = setTimeout(() => {
      void this.pollSigninStep(stepId, sessionId, gen, checkNum + 1)
    }, this.pollIntervalMs)
  }

  private async executeValidatedCall(
    call: ValidatedToolCall,
    existingStepId: string | null,
    gen: number
  ): Promise<{ ran: boolean; waitingForHuman: boolean }> {
    const stepId = existingStepId ?? nextId('step')
    const base: ChatStep = {
      id: stepId,
      tool: call.name,
      label: call.label,
      status: 'running',
      detail: 'Running...',
      args: call.args,
      idempotencyKey: call.idempotencyKey,
      confirm: null,
      retryable: false,
      createdAt: Date.now()
    }
    this.upsertStep(base)
    this.emit(`${call.label}: running.`)
    await this.persist()

    let ok = false
    let detail = ''
    let error = ''
    let waitingForHuman = false

    try {
      switch (call.name) {
        case 'get_state': {
          await this.refreshState()
          ok = true
          detail = 'Read live setup state.'
          break
        }
        case 'set_ai_engine': {
          const r = await this.adapter.setAiEngine(call.args.engine as AiEngine)
          ok = r.ok
          detail = `AI engine set to ${call.args.engine}.`
          error = r.error || 'Could not change AI engine.'
          break
        }
        case 'read_business_context': {
          const r = await this.adapter.readBusinessContext(
            String(call.args.source),
            call.args.platform as BusinessSocialKind | undefined
          )
          ok = r.ok
          if (r.chargeMicros) {
            this.session = { ...this.session, estimatedMicros: this.session.estimatedMicros + r.chargeMicros }
          }
          detail = r.summary ? cleanUntrustedText(r.summary, 180) : 'Saved business context.'
          error = r.error || 'Could not read that site or handle.'
          if (!ok && r.code === 'needs_credit') {
            this.session = {
              ...this.session,
              aiIssue: issueFromModelError('needs_credit', error, r.topUpUrl)
            }
          }
          break
        }
        case 'connect_account': {
          const plat = call.args.platform as BotPlatform
          const r = await this.adapter.startAccountSignin(
            plat,
            call.args.account_id ? String(call.args.account_id) : undefined
          )
          if (gen !== this.runGen) return { ran: true, waitingForHuman: false }
          if (!r.ok || !r.sessionId) {
            ok = false
            error = r.error || 'Could not open the sign-in window.'
          } else {
            this.upsertStep({
              ...base,
              status: 'needs_you',
              detail: 'Sign in inside the browser window that opened. Never type your password in chat.',
              signinSessionId: r.sessionId,
              signinPlatform: plat
            })
            await this.persist()
            this.emit(`Sign in to ${plat} inside the browser window.`)
            void this.pollSigninStep(stepId, r.sessionId, gen)
            return { ran: true, waitingForHuman: true }
          }
          break
        }
        case 'check_account': {
          const r = await this.adapter.checkAccount(String(call.args.account_id))
          ok = r.ok
          detail = r.state ? `Account status: ${r.state}.` : 'Account checked.'
          error = r.error || 'Could not check that account.'
          break
        }
        case 'enable_posting': {
          const r = await this.adapter.setAccountPosting(String(call.args.account_id), Boolean(call.args.posting))
          ok = r.ok
          detail = call.args.posting ? 'Automatic posting is now ON.' : 'Automatic posting is now OFF.'
          error = r.error || 'Could not change posting setting.'
          break
        }
        case 'remove_account': {
          const r = await this.adapter.removeAccount(String(call.args.account_id), Boolean(call.args.purge))
          ok = r.ok
          detail = 'Account removed.'
          error = r.error || 'Could not remove that account.'
          break
        }
        case 'connect_platform': {
          const mk = call.args.marketplace as MarketplaceName
          this.upsertStep({
            ...base,
            status: 'needs_you',
            detail: `Finish signing in to ${mk} in the browser window that opened.`
          })
          this.emit(`Sign in to ${mk} in the browser window.`)
          const r = await this.adapter.connectPlatform(mk, Boolean(call.args.link_accounts))
          ok = r.ok
          detail = r.detail || `Connected ${mk}.`
          error = r.error || `Could not finish connecting ${mk}.`
          waitingForHuman = false
          break
        }
        case 'set_platform_clips': {
          const r = await this.adapter.setPlatformClips(
            call.args.marketplace as MarketplaceName,
            Boolean(call.args.new_clips)
          )
          ok = r.ok
          detail = call.args.new_clips ? 'New clips enabled.' : 'New clips paused.'
          error = r.error || 'Could not update clipping platform.'
          break
        }
        case 'set_topics': {
          const r = await this.adapter.setTopics(
            call.args.topics as string[],
            call.args.account_id ? String(call.args.account_id) : undefined
          )
          ok = r.ok
          detail = r.topics && r.topics.length > 0 ? `Saved topics: ${r.topics.join(', ')}.` : 'Saved topics.'
          error = r.error || 'Could not save topics.'
          break
        }
        case 'list_campaigns': {
          const r = await this.adapter.listCampaigns({
            source: call.args.source as MarketplaceName | undefined,
            search: call.args.search ? String(call.args.search) : undefined,
            scout: Boolean(call.args.scout)
          })
          ok = r.ok
          if (ok && this.liveState && Array.isArray(r.campaigns)) {
            this.liveState = { ...this.liveState, campaigns: r.campaigns }
          }
          detail = `Found ${r.campaigns?.length ?? 0} campaigns.`
          error = r.error || 'Could not read campaigns.'
          break
        }
        case 'set_campaign': {
          const r = await this.adapter.setCampaign(String(call.args.campaign_id), call.args.action as 'work' | 'skip')
          ok = r.ok
          detail = call.args.action === 'work' ? 'Marked campaign to work.' : 'Skipped campaign.'
          error = r.error || 'Could not update campaign.'
          break
        }
        case 'set_profit_profile': {
          const r = await this.adapter.setProfitProfile(
            call.args.profile as ProfitProfile,
            call.args.enabled !== undefined ? Boolean(call.args.enabled) : undefined
          )
          ok = r.ok
          detail = `Campaign picking profile set to ${call.args.profile}.`
          error = r.error || 'Could not update campaign profile.'
          break
        }
        case 'set_limits': {
          const r = await this.adapter.setLimits({
            posting_hours: call.args.posting_hours ? String(call.args.posting_hours) : undefined,
            paid_per_day: call.args.paid_per_day !== undefined ? Number(call.args.paid_per_day) : undefined,
            min_gap_minutes: call.args.min_gap_minutes !== undefined ? Number(call.args.min_gap_minutes) : undefined,
            disk_cap_gb: call.args.disk_cap_gb !== undefined ? Number(call.args.disk_cap_gb) : undefined,
            hold_new_clips: call.args.hold_new_clips !== undefined ? Boolean(call.args.hold_new_clips) : undefined
          })
          ok = r.ok
          detail = 'Daily limits updated.'
          error = r.error || 'Could not update daily limits.'
          break
        }
        case 'set_appeals_mode': {
          const r = await this.adapter.setAppealsMode(
            call.args.mode as AppealMode,
            call.args.about ? String(call.args.about) : undefined
          )
          ok = r.ok
          detail = `Appeals mode set to ${call.args.mode}.`
          error = r.error || 'Could not update appeals mode.'
          break
        }
        case 'send_appeal': {
          const r = await this.adapter.sendAppeal(String(call.args.appeal_id))
          ok = r.ok
          detail = 'Appeal sent.'
          error = r.error || 'Could not send appeal.'
          break
        }
        case 'start_bot': {
          const r = await this.adapter.startBot()
          ok = r.ok
          detail = 'Posting bot started.'
          error = r.error || 'Could not start the bot.'
          break
        }
        case 'stop_bot': {
          const r = await this.adapter.stopBot()
          ok = r.ok
          detail = 'Posting bot stopped.'
          error = r.error || 'Could not stop the bot.'
          break
        }
      }
    } catch (e) {
      ok = false
      error = e instanceof Error ? e.message : String(e)
    }

    if (gen !== this.runGen) {
      return { ran: true, waitingForHuman: false }
    }

    // CH7: Always re-read live app/bot state after running any tool!
    await this.refreshState()
    if (gen !== this.runGen) {
      return { ran: true, waitingForHuman: false }
    }

    if (ok) {
      if (call.mutates) {
        this.markKeyDone(call.idempotencyKey)
      }
      this.upsertStep({
        ...base,
        status: 'done',
        detail,
        error: undefined,
        retryable: false
      })
      this.emit(`${call.label}: done.`)
    } else {
      this.upsertStep({
        ...base,
        status: 'failed',
        detail: undefined,
        error: error || 'Step failed.',
        retryable: true
      })
      this.emit(`${call.label} failed: ${error}`)
    }
    await this.persist()
    return { ran: true, waitingForHuman }
  }
}
