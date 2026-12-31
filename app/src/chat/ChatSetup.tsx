import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'
import KeyModal from '../components/KeyModal'
import { openSettings } from '../components/settingsStore'
import { ChatSetupController } from './controller'
import type { ChatControllerOptions, ChatControllerSnapshot } from './controller'
import { createTauriChatAdapter } from './tauriAdapter'
import { buildSetupSummary } from './tools'
import type { ChatMessage, ChatSetupAdapter, ChatStep, StepStatus } from './types'
import { MAX_MODEL_TURNS } from './types'
import './chat-setup.css'

export interface ChatSetupProps {
  onDone: (dest?: 'home' | 'studio') => void
  onBack?: () => void
  backLabel?: string
  /** Optional adapter override for deterministic simulations and previews. */
  adapter?: ChatSetupAdapter
  controllerOptions?: ChatControllerOptions
}

type TimelineItem =
  | { kind: 'message'; item: ChatMessage; ts: number; order: number }
  | { kind: 'step'; item: ChatStep; ts: number; order: number }

const STATUS_LABEL: Record<StepStatus, string> = {
  running: 'Running',
  done: 'Done',
  needs_you: 'Needs you',
  failed: 'Failed'
}

const ENGINE_LABEL: Record<string, string> = {
  publik: 'Publik API',
  claude: 'Claude Code',
  gemini: 'Gemini key',
  ollama: 'Local Ollama'
}

export function ChatSetup({
  onDone,
  onBack,
  backLabel = 'Back',
  adapter,
  controllerOptions
}: ChatSetupProps) {
  const controllerRef = useRef<ChatSetupController | null>(null)
  if (!controllerRef.current) {
    controllerRef.current = new ChatSetupController(adapter ?? createTauriChatAdapter(), controllerOptions)
  }
  const controller = controllerRef.current

  const [snap, setSnap] = useState<ChatControllerSnapshot>(() => controller.getSnapshot())
  const [draft, setDraft] = useState('')
  const [keyModalOpen, setKeyModalOpen] = useState(false)
  const listRef = useRef<HTMLDivElement | null>(null)
  const inputRef = useRef<HTMLTextAreaElement | null>(null)

  useEffect(() => {
    const unsub = controller.subscribe(setSnap)
    void controller.init()
    return () => {
      unsub()
    }
  }, [controller])

  useEffect(() => {
    const el = listRef.current
    if (el) {
      el.scrollTop = el.scrollHeight
    }
  }, [snap.session.messages.length, snap.session.steps.length, snap.session.finished])

  const timeline = useMemo<TimelineItem[]>(() => {
    const items: TimelineItem[] = []
    snap.session.messages.forEach((m, idx) => {
      items.push({ kind: 'message', item: m, ts: m.createdAt, order: idx })
    })
    snap.session.steps.forEach((s, idx) => {
      items.push({ kind: 'step', item: s, ts: s.createdAt, order: 10000 + idx })
    })
    items.sort((a, b) => (a.ts === b.ts ? a.order - b.order : a.ts - b.ts))
    return items
  }, [snap.session.messages, snap.session.steps])

  const summary = useMemo(
    () => (snap.liveState ? buildSetupSummary(snap.liveState) : null),
    [snap.liveState]
  )

  const progressChips = useMemo(() => {
    const s = snap.liveState
    if (!s) return []
    const hasConnected = s.accounts.some((a) => a.state === 'connected')
    const hasPlatform = s.marketplaces.some(
      (m) => s.connectedPlatforms[m.name] || (m.accounts || []).some((a) => a.state === 'linked')
    )
    return [
      { key: 'ai', label: 'AI', done: true },
      { key: 'site', label: 'Brand', done: s.businessSources.length > 0 },
      { key: 'accounts', label: 'Accounts', done: hasConnected },
      { key: 'platforms', label: 'Platforms', done: hasPlatform },
      { key: 'topics', label: 'Topics', done: s.topics.preferred.length > 0 },
      { key: 'limits', label: 'Limits', done: Boolean(s.limits.paid_per_day) },
      { key: 'appeals', label: 'Appeals', done: Boolean(s.appeals.mode) },
      { key: 'bot', label: 'Bot', done: s.botRunning }
    ]
  }, [snap.liveState])

  const handleSend = useCallback(
    async (textOverride?: string) => {
      const value = (textOverride ?? draft).trim()
      if (!value) return
      const res = await controller.sendMessage(value)
      if (res.sent && textOverride === undefined) {
        setDraft('')
      } else if (res.secretBlocked && textOverride === undefined) {
        // Clear secret text immediately from the composer so it does not linger on screen.
        setDraft('')
      }
      inputRef.current?.focus()
    },
    [controller, draft]
  )

  const handleKeyDown = useCallback(
    (e: KeyboardEvent<HTMLTextAreaElement>) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault()
        void handleSend()
      } else if (e.key === 'Escape') {
        if (snap.busy) {
          e.preventDefault()
          void controller.stop()
        }
      }
    },
    [controller, handleSend, snap.busy]
  )

  const handleAiIssueAction = useCallback(async () => {
    const issue = snap.session.aiIssue
    if (!issue) return
    if (issue.actionKind === 'enter_gemini_key') {
      setKeyModalOpen(true)
      return
    }
    if (issue.actionKind === 'add_credit') {
      const url = issue.topUpUrl || snap.liveState?.publik?.top_up_url
      if (url && adapter?.openTopUp) {
        await adapter.openTopUp(url)
      } else {
        openSettings('ai')
      }
      return
    }
    if (issue.actionKind === 'switch_publik') {
      await controller.sendMessage('Use Publik API')
      return
    }
    if (issue.actionKind === 'open_ai_settings') {
      openSettings('ai')
      return
    }
    if (issue.actionKind === 'guided_only') {
      if (issue.code === 'server_unreachable') {
        await controller.retryAiMode()
      } else {
        controller.enableGuidedMode()
      }
    }
  }, [adapter, controller, snap.liveState?.publik?.top_up_url, snap.session.aiIssue])



  const engineLabel = snap.liveState ? ENGINE_LABEL[snap.liveState.engine] ?? snap.liveState.engine : 'Publik API'
  const turnsLeft = Math.max(0, (controllerOptions?.maxTurns ?? MAX_MODEL_TURNS) - snap.session.turnCount)

  return (
    <div className="ch-shell" data-testid="chat-setup-root">
      <div className="ch-sr-only" role="status" aria-live="polite" aria-atomic="true">
        {snap.announcement}
      </div>

      <header className="ch-header">
        <div className="ch-head-left">
          <div className="ch-title-row">
            <h1 className="ch-title">Set up by chat</h1>
            <span className="ch-pill" title="Current AI engine">
              {snap.session.guidedMode ? 'Guided mode' : engineLabel}
            </span>
            {!snap.session.guidedMode && (
              <span className="ch-meta">{turnsLeft} AI turns left</span>
            )}
          </div>
          {progressChips.length > 0 && (
            <div className="ch-progress" aria-label="Setup checklist">
              {progressChips.map((chip) => (
                <span
                  key={chip.key}
                  className={`ch-prog-chip${chip.done ? ' ch-prog-done' : ''}`}
                >
                  <span className="ch-prog-dot" aria-hidden="true" />
                  {chip.label}
                </span>
              ))}
            </div>
          )}
        </div>

        <div className="ch-head-actions">
          {snap.busy && (
            <button
              type="button"
              className="ch-btn ch-btn-stop"
              onClick={() => void controller.stop()}
            >
              Stop
            </button>
          )}
          <button
            type="button"
            className="ch-btn"
            onClick={() => controller.finishSetup()}
            disabled={snap.loading}
          >
            Summary
          </button>
          <button
            type="button"
            className="ch-btn"
            onClick={() => void controller.reset()}
            disabled={snap.loading}
          >
            Start over
          </button>
          {onBack ? (
            <button type="button" className="ch-btn" onClick={onBack}>
              {backLabel}
            </button>
          ) : (
            <button type="button" className="ch-btn ch-btn-main" onClick={() => onDone('home')}>
              Done
            </button>
          )}
        </div>
      </header>

      {snap.session.aiIssue && (
        <div className="ch-issue-bar" role="status" data-testid="chat-ai-issue">
          <span className="ch-issue-text">{snap.session.aiIssue.message}</span>
          <div className="ch-issue-acts">
            <button
              type="button"
              className="ch-btn ch-btn-main ch-btn-sm"
              onClick={() => void handleAiIssueAction()}
            >
              {snap.session.aiIssue.actionLabel}
            </button>
            {snap.session.aiIssue.actionKind !== 'enter_gemini_key' && (
              <button
                type="button"
                className="ch-btn ch-btn-sm"
                onClick={() => setKeyModalOpen(true)}
              >
                Use Gemini key
              </button>
            )}
          </div>
        </div>
      )}

      <main className="ch-stream" ref={listRef} aria-label="Setup conversation">
        {snap.loading && (
          <div className="ch-loading" aria-busy="true">
            Reading your app state...
          </div>
        )}

        {!snap.loading &&
          timeline.map((entry) => {
            if (entry.kind === 'message') {
              const m = entry.item
              return (
                <div
                  key={m.id}
                  className={`ch-msg ch-msg-${m.role}`}
                  data-role={m.role}
                >
                  <span className="ch-msg-who">
                    {m.role === 'user' ? 'You' : 'Setup agent'}
                  </span>
                  <p className="ch-msg-text">{m.text}</p>
                </div>
              )
            }

            const step = entry.item
            return (
              <section
                key={step.id}
                className={`ch-step ch-step-${step.status}`}
                aria-label={`${step.label}: ${STATUS_LABEL[step.status]}`}
                data-step-status={step.status}
              >
                <div className="ch-step-head">
                  <strong className="ch-step-label">{step.label}</strong>
                  <span className={`ch-badge ch-badge-${step.status}`}>
                    {STATUS_LABEL[step.status]}
                  </span>
                </div>

                {step.detail && <p className="ch-step-detail">{step.detail}</p>}
                {step.error && (
                  <p className="ch-step-error" role="alert">
                    {step.error}
                  </p>
                )}

                {step.status === 'needs_you' && step.confirm && (
                  <div className="ch-step-actions">
                    <button
                      type="button"
                      className={`ch-btn ch-btn-sm ${step.confirm.danger ? 'ch-btn-danger' : 'ch-btn-main'}`}
                      onClick={() => void controller.confirmStep(step.id)}
                      disabled={snap.busy}
                    >
                      {step.confirm.confirmLabel}
                    </button>
                    <button
                      type="button"
                      className="ch-btn ch-btn-sm"
                      onClick={() => void controller.cancelConfirmation(step.id)}
                      disabled={snap.busy}
                    >
                      Cancel
                    </button>
                  </div>
                )}

                {step.status === 'needs_you' && step.signinSessionId && (
                  <div className="ch-step-actions">
                    {Array.isArray(step.channels) && step.channels.length > 0 && (
                      <div className="ch-channel-list">
                        {step.channels.map((ch) => (
                          <button
                            key={ch.channel_id}
                            type="button"
                            className="ch-btn ch-btn-main ch-btn-sm"
                            onClick={() =>
                              void controller.pickSigninChannel(step.id, ch.channel_id, ch.handle || undefined)
                            }
                          >
                            {ch.title || ch.handle || ch.channel_id}
                          </button>
                        ))}
                      </div>
                    )}
                    <button
                      type="button"
                      className="ch-btn ch-btn-sm"
                      onClick={() => void controller.cancelSigninStep(step.id)}
                    >
                      Cancel sign-in
                    </button>
                  </div>
                )}

                {step.status === 'failed' && step.retryable && (
                  <div className="ch-step-actions">
                    <button
                      type="button"
                      className="ch-btn ch-btn-sm"
                      onClick={() => void controller.retryStep(step.id)}
                      disabled={snap.busy}
                    >
                      Retry
                    </button>
                  </div>
                )}
              </section>
            )
          })}

        {snap.session.finished && summary && (
          <section className="ch-summary" aria-label="Setup summary" data-testid="chat-setup-summary">
            <h2 className="ch-summary-title">Setup summary</h2>
            <dl className="ch-summary-grid">
              {summary.items.map((item) => (
                <div key={item.label} className="ch-summary-row">
                  <dt>{item.label}</dt>
                  <dd className={item.ready ? 'ch-sum-ready' : 'ch-sum-muted'}>{item.value}</dd>
                </div>
              ))}
            </dl>
            <div className="ch-summary-next">
              <h3>What happens next</h3>
              <ul>
                {summary.nextSteps.map((line, i) => (
                  <li key={i}>{line}</li>
                ))}
              </ul>
            </div>
            <div className="ch-summary-acts">
              <button type="button" className="ch-btn ch-btn-main" onClick={() => onDone('home')}>
                Go to Home
              </button>
              <button type="button" className="ch-btn" onClick={() => onDone('studio')}>
                Open Studio
              </button>
            </div>
          </section>
        )}
      </main>

      <footer className="ch-footer">
        <div className="ch-footer-inner">
        {snap.secretWarning && (
          <div className="ch-secret-alert" role="alert" data-testid="chat-secret-alert">
            <span>{snap.secretWarning.guidance}</span>
            <div className="ch-issue-acts">
              {snap.secretWarning.action === 'open_key_modal' && (
                <button
                  type="button"
                  className="ch-btn ch-btn-main ch-btn-sm"
                  onClick={() => {
                    controller.clearSecretWarning()
                    setKeyModalOpen(true)
                  }}
                >
                  Enter Gemini key
                </button>
              )}
              <button
                type="button"
                className="ch-btn ch-btn-sm"
                onClick={() => controller.clearSecretWarning()}
              >
                Dismiss
              </button>
            </div>
          </div>
        )}

        {snap.session.quickReplies.length > 0 && !snap.busy && (
          <div className="ch-quick-row" aria-label="Quick answers">
            {snap.session.quickReplies.map((q) => (
              <button
                key={q}
                type="button"
                className="ch-chip"
                onClick={() => void handleSend(q)}
              >
                {q}
              </button>
            ))}
          </div>
        )}

        <form
          className="ch-composer"
          onSubmit={(e) => {
            e.preventDefault()
            void handleSend()
          }}
        >
          <label className="ch-sr-only" htmlFor="ch-input">
            Tell the setup agent what you want to set up
          </label>
          <textarea
            id="ch-input"
            ref={inputRef}
            className="ch-input"
            rows={2}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder="Example: Gaming clips on YouTube and TikTok, 2 a day, mysite.com"
            disabled={snap.loading}
          />
          {snap.busy ? (
            <button
              type="button"
              className="ch-btn ch-btn-stop ch-send"
              onClick={() => void controller.stop()}
            >
              Stop
            </button>
          ) : (
            <button
              type="submit"
              className="ch-btn ch-btn-main ch-send"
              disabled={!draft.trim() || snap.loading}
            >
              Send
            </button>
          )}
        </form>
        </div>
      </footer>

      {keyModalOpen && (
        <KeyModal
          onClose={() => {
            setKeyModalOpen(false)
            void controller.retryAiMode()
          }}
        />
      )}
    </div>
  )
}

export default ChatSetup
